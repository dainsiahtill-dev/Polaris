"""Adopt retained worker outputs into one frozen, independently verifiable parent candidate."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from polaris.cells.roles.runtime.internal.engineering_io import run_owned_io
from polaris.cells.roles.runtime.internal.engineering_research_exchange import (
    DESCRIPTOR_LIMIT,
    FILE_LIMIT,
    PUBLICATION_LIMIT,
    _create_once,
    eligible_path,
    source_paths,
)
from polaris.cells.roles.runtime.internal.engineering_session import EngineeringSessionConflictError, existing_journal
from polaris.cells.roles.runtime.internal.engineering_work_plan import (
    _changed_view,
    _plan_transaction,
    load_work_document,
    read_work_attempts,
)
from polaris.cells.roles.runtime.internal.engineering_work_worker import (
    Resolver,
    _journal,
    _parent_worker,
    _request_key,
    _session,
)
from polaris.cells.roles.runtime.internal.engineering_work_worker_policy import worker_grant
from polaris.cells.roles.runtime.public.contracts.engineering_run import PermissionScope, RunLimits
from polaris.kernelone.fs import guarded_create_directory, read_guarded_regular_file_snapshot
from polaris.kernelone.fs.guarded_metadata import GuardedMetadataError, list_guarded_directory, read_guarded_metadata

if TYPE_CHECKING:
    from polaris.cells.roles.runtime.public.engineering_service import EngineeringRunService

Fetcher=Callable[[dict[str,Any],str,str,int,str,bool],Awaitable[dict[str,Any]]]
MARKER="_polaris_candidate.json"


def _wire(value:object)->bytes:
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode("utf-8")


def _sha(data:bytes)->str:
    return hashlib.sha256(data).hexdigest()


def _attempt(owner:EngineeringRunService,plan:str,attempt:str)->dict[str,Any]:
    rows=read_work_attempts(owner.store,plan)
    found=next((r for r in rows if r["attempt_id"]==attempt),None)
    if found is None:
        raise KeyError("attempt is not in the selected immutable plan")
    return found


def _source(workspace:Path,plan:str,attempt:dict[str,Any],parent:str)->tuple[dict[str,Any],dict[str,dict[str,Any]]]:
    worker=attempt["detail_json"].get("worker",{})
    obs=worker.get("observation",{})
    run=obs.get("run") or {}
    intent=worker.get("intent",{})
    if worker.get("state")!="settled" or obs.get("run_status")!="completed" or not run.get("instance") or intent.get("parent_instance")!=parent:
        raise ValueError("candidate source requires a settled, completed child run")
    grant=worker_grant(parent,run["instance"])
    if grant.parent_workspace!=str(workspace) or grant.worker_workspace!=run.get("workspace"):
        raise PermissionError("candidate source is outside its original worker peer grant")
    checked=_parent_worker(grant,plan,attempt["attempt_id"])
    if checked["intent"]["key"]!=intent.get("key") or _session(intent["key"])!=run.get("run_id"):
        raise ValueError("candidate source run does not match the selected plan attempt")
    names=intent.get("outputs")
    if not isinstance(names,list) or not names or not set(names)<=grant.outputs.keys():
        raise PermissionError("host must grant each declared work output an exportable file")
    paths=source_paths([grant.outputs[n] for n in names])
    child=Path(grant.worker_workspace)
    with existing_journal(child,_journal(child)) as (db,_):
        row=db.execute("SELECT status,verification,workspace_revision,request_key FROM runs WHERE session_id=? AND workspace=?",(run["run_id"],str(child))).fetchone()
        event=db.execute("SELECT seq,payload FROM events WHERE session_id=? AND kind='verification_completed' ORDER BY seq DESC LIMIT 1",(run["run_id"],)).fetchone()
    if not row or not event or row["status"]!="completed" or row["verification"]!="passed" or row["request_key"]!=intent["key"]:
        raise ValueError("child candidate has no current passing engineering verification")
    payload=json.loads(event["payload"])
    binding=payload.get("input_binding",{})
    checkpoint=binding.get("verified_checkpoint") or {}
    if payload.get("verification")!="passed" or payload.get("workspace_revision")!=row["workspace_revision"] or checkpoint.get("status")!="available":
        raise ValueError("child verification did not retain this checkpoint")
    manifest=binding.get("result_manifest",{})
    files={}
    for path in paths:
        item=manifest.get(str(child/path),{})
        metadata=item.get("metadata",[])
        if not isinstance(item.get("sha256"),str) or len(metadata)<5 or not stat.S_ISREG(metadata[2]) or metadata[3]!=1:
            raise ValueError("worker output is not a regular file in the verified child manifest")
        files[path]={"path":path,"sha256":item["sha256"],"bytes":metadata[4],"executable":bool(metadata[2]&0o100)}
    source={"instance":run["instance"],"workspace":str(child),"run_id":run["run_id"],"plan_sha256":plan,"task_id":attempt["task_id"],
            "attempt_id":attempt["attempt_id"],"verification_seq":event["seq"],"checkpoint_sha256":checkpoint["sha256"]}
    return source,files


def export_worker_outputs(owner:EngineeringRunService,*,workspace:Path,session_id:str,local_instance:str,parent_instance:str,
                          verification_seq:int,checkpoint_sha256:str,include_contents:bool=False)->dict[str,Any]:
    """Export only host-authorized logical outputs of this verified worker; no caller-selected file paths."""
    owner._assert_workspace(workspace)
    row=owner.store.load_run(session_id,workspace=workspace)
    key=str(row.get("request_key") or "")
    parts=key.split("~")
    if len(parts)!=6 or parts[:3]!=["work-worker-v1",parent_instance,local_instance] or _session(key)!=session_id:
        raise PermissionError("not this worker's authorized export")
    _,_,_,plan,attempt,_namespace=parts
    grant=worker_grant(parent_instance,local_instance)
    if str(workspace)!=grant.worker_workspace or _request_key(grant,plan,attempt)!=key:
        raise PermissionError("worker export namespace changed")
    source_attempt=next((r for r in read_work_attempts(Path(grant.parent_workspace),plan) if r["attempt_id"]==attempt),{})
    source,files=_source(Path(grant.parent_workspace),plan,source_attempt,parent_instance)
    if source["verification_seq"]!=verification_seq or source["checkpoint_sha256"]!=checkpoint_sha256:
        raise ValueError("worker checkpoint or verification version changed")
    scope=owner._revalidated_scope(row)
    if any(not eligible_path(workspace,path,scope,write=False) for path in files):
        raise PermissionError("current host policy denies the selected worker output")
    with tempfile.TemporaryDirectory(prefix="polaris-worker-export-") as temporary:
        restored=owner.export_verified_candidate(session_id,destination=Path(temporary)/"verified",verification_seq=verification_seq)
        for path,item in files.items():
            data=read_guarded_regular_file_snapshot(restored,path,FILE_LIMIT).content
            if len(data)!=item["bytes"] or _sha(data)!=item["sha256"]:
                raise ValueError("retained worker checkpoint differs from its verification manifest")
            if include_contents:
                item["content"]=base64.b64encode(data).decode("ascii")
    return {"schema":"engineering.worker-outputs.v1","source":source,"files":list(files.values())}


async def _fetch(owner:EngineeringRunService,plan:str,attempt:dict[str,Any],parent:str,resolve:Resolver,fetch:Fetcher,contents:bool)->tuple[dict[str,Any],dict[str,dict[str,Any]],dict[str,bytes]]:
    source,files=await run_owned_io(partial(_source,owner.workspace,plan,attempt,parent))
    peer=await run_owned_io(partial(resolve,source["instance"]))
    if peer.get("workspace")!=source["workspace"] or peer.get("instance_id")!=source["instance"]:
        raise PermissionError("exporting worker registration changed")
    blob=await fetch(peer,parent,source["run_id"],source["verification_seq"],source["checkpoint_sha256"],contents)
    if blob.get("schema")!="engineering.worker-outputs.v1" or blob.get("source")!=source or not isinstance(blob.get("files"),list):
        raise ValueError("worker export belongs to a different plan, run or candidate")
    seen=set()
    result={}
    for row in blob["files"]:
        if not isinstance(row,dict):
            raise ValueError("invalid exported worker file")
        item={k:v for k,v in row.items() if k!="content"}
        path=item.get("path")
        if not isinstance(path,str) or path in seen or files.get(path)!=item:
            raise ValueError("worker export disagrees with the verified source manifest")
        seen.add(path)
        if contents:
            encoded=row.get("content")
            if not isinstance(encoded,str) or len(encoded)!=(item["bytes"]+2)//3*4 or item["bytes"]>FILE_LIMIT:
                raise ValueError("invalid worker body length")
            decoded=base64.b64decode(encoded,validate=True)
            if len(decoded)!=item["bytes"] or _sha(decoded)!=item["sha256"]:
                raise ValueError("worker output bytes differ from their observed SHA")
            result[path]=decoded
    if seen!=files.keys():
        raise ValueError("worker export omitted a verified output")
    return source,files,result


def _submit(owner:EngineeringRunService,plan:str,attempt:str,candidate:str,evidence:list[dict[str,str]])->dict[str,Any]:
    current=_attempt(owner,plan,attempt)
    if current["status"] in {"submitted","accepted"}:
        if current.get("candidate_sha256")!=candidate or json.loads(current["evidence_json"])!=evidence:
            raise EngineeringSessionConflictError("this attempt already submitted a different candidate")
        return {"candidate_sha256":candidate,"replayed":True,"view":owner.work_plan_view(workspace=owner.workspace,plan_sha256=plan)}
    if current["status"]!="reserved":
        raise EngineeringSessionConflictError("a stale or uncertain attempt cannot submit a candidate")
    result=owner._submit_work_locked(plan_sha256=plan,attempt_id=attempt,candidate_sha256=candidate,evidence=evidence)
    if not result.get("applied"):
        raise EngineeringSessionConflictError("candidate submission was not applied to the current attempt")
    return {**result,"candidate_sha256":candidate,"replayed":False}


async def submit_worker_candidate(owner:EngineeringRunService,*,workspace:Path,plan_sha256:str,attempt_id:str,
                                  parent_instance:str,resolve_peer:Resolver,fetch_outputs:Fetcher)->dict[str,Any]:
    owner._assert_workspace(workspace)
    original=await run_owned_io(partial(_attempt,owner,plan_sha256,attempt_id))
    source,_,_=await _fetch(owner,plan_sha256,original,parent_instance,resolve_peer,fetch_outputs,False)
    sha=source["checkpoint_sha256"]
    evidence=[{"kind":"artifact","ref":"worker-checkpoint:"+sha},{"kind":"observation","ref":f"worker-verification:{source['run_id']}:{source['verification_seq']}"}]
    def settle()->dict[str,Any]:
        with owner.store.acquire_workspace(owner.workspace):
            actual,_=_source(workspace,plan_sha256,_attempt(owner,plan_sha256,attempt_id),parent_instance)
            if actual!=source:
                raise EngineeringSessionConflictError("worker source changed before submission")
            return _submit(owner,plan_sha256,attempt_id,sha,evidence)
    return await run_owned_io(settle)


def _branches(owner:EngineeringRunService,plan:str,attempt_id:str)->tuple[dict[str,Any],list[dict[str,Any]]]:
    attempt=_attempt(owner,plan,attempt_id)
    document=load_work_document(owner.store,plan)
    catalog={t["id"]:t for t in document["tasks"]}
    task=catalog[attempt["task_id"]]
    if task["kind"]!="integration" or attempt["status"] not in {"reserved","submitted","accepted"}:
        raise ValueError("adoption requires this plan's active integration attempt")
    pending=list(task["depends_on"])
    ancestors=set()
    while pending:
        current=pending.pop()
        if current not in ancestors:
            ancestors.add(current)
            pending.extend(catalog[current]["depends_on"])
    view=owner.work_plan_view(workspace=owner.workspace,plan_sha256=plan)
    tasks={t["id"]:t for t in view["tasks"]}
    attempts=read_work_attempts(owner.store,plan)
    selected=[]
    for task_id in sorted(ancestors):
        state=tasks[task_id]
        row=next((a for a in attempts if a["attempt_id"]==state.get("attempt_id") and a["task_id"]==task_id),None)
        if not row or row["status"]!="accepted":
            raise ValueError("a required branch has no currently accepted source attempt")
        selected.append(row)
    if not selected:
        raise ValueError("integration has no verified worker branches")
    return attempt,selected


def _note_incompatible(owner:EngineeringRunService,plan:str,attempt:str,path:str,retained:str|None,rejected:str|None)->None:
    with _plan_transaction(owner.store,plan) as db:
        row=db.execute("SELECT detail_json FROM engineering_work_attempts WHERE attempt_id=? AND plan_sha256=?",(attempt,plan)).fetchone()
        if not row:
            raise EngineeringSessionConflictError("integration attempt disappeared")
        detail=json.loads(row[0])
        detail["integration_conflict"]={"path":path,"retained_sha256":retained,"rejected_sha256":rejected}
        db.execute("UPDATE engineering_work_attempts SET detail_json=? WHERE attempt_id=?",(json.dumps(detail,ensure_ascii=False),attempt))
        _changed_view(owner.store,db,plan,attempt_id=attempt,transition="candidate_incompatible")


def _record(owner:EngineeringRunService,plan:str,attempt:str,record:dict[str,Any])->None:
    with _plan_transaction(owner.store,plan) as db:
        row=db.execute("SELECT detail_json FROM engineering_work_attempts WHERE attempt_id=? AND plan_sha256=?",(attempt,plan)).fetchone()
        if not row:
            raise EngineeringSessionConflictError("integration attempt disappeared")
        detail=json.loads(row[0])
        if detail.get("adoption")==record:
            return
        detail["adoption"]=record
        db.execute("UPDATE engineering_work_attempts SET detail_json=? WHERE attempt_id=?",(json.dumps(detail,ensure_ascii=False),attempt))
        _changed_view(owner.store,db,plan,attempt_id=attempt,transition="candidate_"+record["phase"])


def _mode(workspace:Path,path:str,executable:bool)->None:
    if not executable:
        return
    meta=read_guarded_metadata(str(workspace),path)
    fd=os.open(workspace/path,os.O_RDONLY|os.O_NOFOLLOW)
    try:
        current=os.fstat(fd)
        if (current.st_dev,current.st_ino,current.st_nlink)!=(meta.device,meta.inode,1):
            raise ValueError("candidate executable identity changed")
        os.fchmod(fd,0o700)
    finally:
        os.close(fd)


def _tree(workspace:Path,dest:str,manifest:dict[str,Any])->None:
    expected={r["path"]:r for r in manifest["files"]}
    expected[MARKER]={"sha256":_sha(_wire(manifest)),"executable":False}
    folders={str(p) for name in expected for p in Path(name).parents if str(p)!="."}
    seen=set()
    stack=[""]
    while stack:
        prefix=stack.pop()
        folder=f"{dest}/{prefix}" if prefix else dest
        listing=list_guarded_directory(str(workspace),folder,max_entries=len(expected)+len(folders)+1)
        if not listing.complete:
            raise ValueError("candidate directory exceeds its declared membership")
        for entry in listing.entries:
            name=f"{prefix}/{entry.name}" if prefix else entry.name
            if stat.S_ISDIR(entry.metadata.mode) and name in folders:
                stack.append(name)
                continue
            item=expected.get(name)
            if item is None or not stat.S_ISREG(entry.metadata.mode) or entry.metadata.nlink!=1 or bool(entry.metadata.mode&0o100)!=item["executable"]:
                raise ValueError("candidate directory contains an undeclared or changed member")
            content=read_guarded_regular_file_snapshot(workspace,f"{dest}/{name}",FILE_LIMIT).content
            if _sha(content)!=item["sha256"]:
                raise ValueError("candidate member differs from the submitted manifest")
            seen.add(name)
    if seen!=expected.keys():
        raise ValueError("candidate is missing a submitted member")


def _recorded_effect_matches(workspace:Path,destination:str,record:Mapping[str,Any])->bool:
    """True only when the lost receipt's directory and every declared byte are still on disk."""
    manifest=record.get("manifest")
    directory=record.get("directory")
    if not isinstance(manifest,dict) or manifest.get("destination")!=destination:
        return False
    if not isinstance(directory,list) or len(directory)!=2 or any(type(item) is not int for item in directory):
        return False
    try:
        exists=read_guarded_metadata(str(workspace),destination)
    except GuardedMetadataError as error:
        if error.code=="guarded_metadata_missing":
            return False
        raise
    if [exists.device,exists.inode]!=directory:
        return False
    try:
        _tree(workspace,destination,manifest)
    except ValueError:
        return False
    return True


def verify_adopted_candidate(owner:EngineeringRunService,plan_sha256:str,candidate_sha256:str,result_manifest:Mapping[str,Any])->None:
    candidates=[r["detail_json"]["adoption"] for r in read_work_attempts(owner.store,plan_sha256) if "adoption" in r["detail_json"]]
    if not candidates:
        return
    record=next((r for r in candidates if r["candidate_sha256"]==candidate_sha256 and r["phase"]=="materialized"),None)
    if record is None:
        raise ValueError("candidate is not a materialized adoption of this plan")
    manifest=record["manifest"]
    root=owner.workspace/manifest["destination"]
    if _sha(_wire(manifest))!=candidate_sha256:
        raise ValueError("candidate adoption record is inconsistent")
    _tree(owner.workspace,manifest["destination"],manifest)
    expected={str(root/r["path"]):r["sha256"] for r in manifest["files"]}
    expected[str(root/MARKER)]=candidate_sha256
    actual={p:v.get("sha256") for p,v in result_manifest.items() if Path(p).is_relative_to(root) and isinstance(v,Mapping) and v.get("sha256")}
    if expected!=actual:
        raise ValueError("candidate files were not all confirmed by this current native verification")


async def integrate_worker_candidates(owner:EngineeringRunService,*,workspace:Path,plan_sha256:str,attempt_id:str,parent_instance:str,
                                      destination:str,scope:PermissionScope,limits:RunLimits,resolve_peer:Resolver,fetch_outputs:Fetcher,
                                      known_version:str|None=None)->dict[str,Any]:
    owner._assert_workspace(workspace)
    source_paths([destination])
    if not eligible_path(workspace,destination,scope,write=True):
        raise PermissionError("host policy does not authorize this candidate destination")
    attempt,branches=await run_owned_io(partial(_branches,owner,plan_sha256,attempt_id))
    conflict=attempt["detail_json"].get("integration_conflict")
    if known_version is not None:
        if type(known_version) is not str or len(known_version)!=64 or any(ch not in "0123456789abcdef" for ch in known_version):
            raise ValueError("known version must be a 64 character sha256")
        if not isinstance(conflict,dict) or conflict.get("retained_sha256")!=known_version or conflict.get("rejected_sha256")==known_version:
            raise ValueError("selected version is not the retained known version")
        if not isinstance(conflict.get("path"),str) or not conflict["path"]:
            raise ValueError("selected version is not the retained known version")
    selected_path=conflict["path"] if known_version is not None and isinstance(conflict,dict) else None
    if attempt["detail_json"].get("adoption",{}).get("manifest",{}).get("destination",destination)!=destination:
        raise EngineeringSessionConflictError("integration attempt already selected a different destination")
    sources=[]
    files:dict[str,dict[str,Any]]={}
    bodies:dict[str,bytes]={}
    size=0
    for branch in branches:
        if limits.deadline is not None and time.time()>=limits.deadline:
            raise TimeoutError("candidate collection deadline expired")
        source,items,data=await _fetch(owner,plan_sha256,branch,parent_instance,resolve_peer,fetch_outputs,True)
        if source["checkpoint_sha256"]!=branch["candidate_sha256"]:
            raise ValueError("accepted branch differs from the verified worker checkpoint")
        sources.append(source)
        for path,item in items.items():
            incompatible=path==MARKER or path.startswith(MARKER+"/") or (path in files and (files[path]!=item or bodies[path]!=data[path]))
            if incompatible and known_version is not None and path==selected_path and path in files and files[path].get("sha256")==known_version and item.get("sha256")!=known_version:
                continue
            if incompatible:
                retained = files.get(path)
                await run_owned_io(partial(
                    _note_incompatible, owner, plan_sha256, attempt_id, path,
                    None if retained is None else retained.get("sha256"), item.get("sha256"),
                ))
                raise ValueError("incompatible worker files for candidate path "+path)
            if path not in files:
                size+=item["bytes"]
                if size>PUBLICATION_LIMIT:
                    raise ValueError("candidate exceeds the publication byte bound")
                files[path]=item
                bodies[path]=data[path]
    if any(str(p) in files for name in files for p in Path(name).parents):
        raise ValueError("incompatible candidate file and directory")
    manifest={"schema":"engineering.integrated-candidate.v1","parent_instance":parent_instance,"plan_sha256":plan_sha256,
              "attempt_id":attempt_id,"destination":destination,"sources":sources,"files":[files[n] for n in sorted(files)]}
    if known_version is not None:
        manifest["known_version"]={"path":selected_path,"sha256":known_version}
    marker=_wire(manifest)
    if len(marker)>DESCRIPTOR_LIMIT:
        raise ValueError("candidate manifest exceeds the descriptor bound")
    sha=_sha(marker)
    evidence=[{"kind":"artifact","ref":"workspace:"+destination+"/"+MARKER}]

    def materialize()->dict[str,Any]:
        with owner.store.acquire_workspace(workspace):
            live,rows=_branches(owner,plan_sha256,attempt_id)
            if [(r["attempt_id"],r["candidate_sha256"]) for r in rows]!=[(s["attempt_id"],s["checkpoint_sha256"]) for s in sources]:
                raise EngineeringSessionConflictError("candidate branch versions changed before adoption")
            old=live["detail_json"].get("adoption")
            if old and old.get("candidate_sha256")!=sha:
                raise EngineeringSessionConflictError("integration attempt already has a different source candidate")
            if old and old.get("phase") in {"unknown","staging"} and (old.get("phase")=="unknown" or old.get("directory")):
                matched=live["status"] in {"reserved","submitted","accepted"} and _recorded_effect_matches(workspace,destination,old)
                if not matched:
                    if old.get("phase")!="unknown":
                        _record(owner,plan_sha256,attempt_id,{**old,"phase":"unknown","failure":"unconfirmed"})
                    raise ValueError("unconfirmed integration effect; refusing another write")
                old={**old,"phase":"materialized"}
                _record(owner,plan_sha256,attempt_id,old)
            if old and old.get("phase")=="materialized":
                _tree(workspace,destination,manifest)
                return _submit(owner,plan_sha256,attempt_id,sha,evidence)
            if live["status"]!="reserved" or (limits.deadline is not None and time.time()>=limits.deadline):
                raise ValueError("integration attempt is not available for adoption")
            names=[*(destination+"/"+name for name in files),destination+"/"+MARKER]
            if not all(eligible_path(workspace,name,scope,write=True) for name in names):
                raise PermissionError("candidate member exceeds the current write scope")
            try:
                exists=read_guarded_metadata(str(workspace),destination)
            except GuardedMetadataError as error:
                if error.code!="guarded_metadata_missing":
                    raise
                exists=None
            if exists and (not old or old.get("directory")!=[exists.device,exists.inode]):
                raise EngineeringSessionConflictError("candidate destination already exists without a matching directory receipt")
            record=old or {"phase":"staging","manifest":manifest,"candidate_sha256":sha,"deadline":limits.deadline}
            if known_version is not None:
                record={**record,"known_version":{"path":selected_path,"sha256":known_version}}
            if record["deadline"] is not None and time.time()>=record["deadline"]:
                raise TimeoutError("original integration deadline expired")
            _record(owner,plan_sha256,attempt_id,record)
            try:
                if not exists:
                    if record.get("directory"):
                        raise ValueError("the previously recorded candidate directory disappeared")
                    receipt=guarded_create_directory(str(workspace),destination,parents=True)
                    record={**record,"directory":list(receipt.target_identity)}
                    _record(owner,plan_sha256,attempt_id,record)
                for path,data in bodies.items():
                    location=destination+"/"+path
                    guarded_create_directory(str(workspace),str(Path(location).parent),parents=True,exist_ok=True)
                    _create_once(workspace,location,data)
                    _mode(workspace,location,files[path]["executable"])
                _create_once(workspace,destination+"/"+MARKER,marker)
                _tree(workspace,destination,manifest)
                _record(owner,plan_sha256,attempt_id,{**record,"phase":"materialized"})
            except (ValueError,RuntimeError,OSError) as error:
                _record(owner,plan_sha256,attempt_id,{**record,"phase":"unknown","failure":type(error).__name__})
                raise
            return _submit(owner,plan_sha256,attempt_id,sha,evidence)
    return await run_owned_io(materialize)
