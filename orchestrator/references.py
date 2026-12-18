"""A job's references: the files, links and pasted text a person gives the AI to work from.

They are stored where they always were (`job["reference_artifacts"]`, connected-app items in `external_links` too, linked logs in
`last_manual_log_paths`), and older records are read as they are. `records` is the one view of all of them; `add`, `update` and
`remove` change a job record inside the caller's locked update. Nothing here runs the job, changes its plan or deletes a file.

While a run works on the job, what is added waits in a file beside it (`wait`): a run saves the whole record when it finishes and
would write over the addition. The prompts read that file too (`waiting`), so the next step sees it, and `settle` moves it onto the
record once nothing is running.

The project's own references (`of_project`) are kept in `.orchestrator/references.json` in the same shape, so the same functions
read and change them. Using one on a job copies its record, not its file. Every prompt lists them in a line each (`project_index`).

A record: {id, name, kind, storage, description, detail, size?, available, url?, file?, image?, can}
    kind      file, folder, link, app or log
    storage   copy (an upload Orchestrator keeps), project (a file of the project, used where it is), link, app,
              local (on a computer, never uploaded: local_references.py)
    can       what may be done with it on the job page: edit, replace, remove
    available False when the file can't be found on this computer, None when that can't be checked here"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from orchestrator import job_files, local_references, resource_recovery

IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
KINDS = {"copy": "Uploaded file", "project": "Project document", "link": "Link", "log": "Log"}


def ref_id(ref: dict[str, Any]) -> str:
    """The reference's id; one recorded before they had ids gets the same one every time it is read."""
    if ref.get("id"):
        return str(ref["id"])
    seed = "\n".join(str(ref.get(k) or "") for k in ("path", "url", "provider", "ref", "added_at")) + (json.dumps(ref["locations"]) if ref.get("locations") else "")
    return "r-" + hashlib.sha256(seed.encode()).hexdigest()[:12]


def _same_source(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return all((a.get(k) or "") == (b.get(k) or "") for k in ("path", "url", "locations"))


def _both(known: dict[str, Any], ref: dict[str, Any]) -> list[str]:
    """What a reference was already said to have, and what it is now said to have too."""
    return list(dict.fromkeys([*(known.get("supplies") or []), *ref["supplies"]]))


def _stored_name(path: str) -> str:
    return re.sub(r"^\d{8}-\d{6}-[0-9a-f]{6}-", "", PurePosixPath(path).name)


def _app_link(ref: dict[str, Any], links: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The connected-app item this artifact is the saved text or picture of."""
    if ref.get("provider"):
        return next((x for x in links if (x.get("provider"), x.get("ref")) == (ref["provider"], ref.get("ref"))), None)
    return next((x for x in links if ref.get("path") and x.get("url") and x["url"] == ref.get("url")), None)


def _links(job: dict[str, Any]) -> list[dict[str, Any]]:
    """The connected-app items the AI uses; one removed as a reference is still linked, but isn't here."""
    return [x for x in job.get("external_links") or [] if isinstance(x, dict) and not x.get("reference_removed")]


def records(job: dict[str, Any], root: Path, runtime: Path, logs: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    links = _links(job)
    out, shown_links = [], []
    for ref in job.get("reference_artifacts") or []:
        if not isinstance(ref, dict):
            continue
        path, url = str(ref.get("path") or ""), str(ref.get("url") or "")
        app = _app_link(ref, links)
        if app is not None:
            if any(app is x for x in shown_links):
                continue  # the item's picture: part of the same reference
            shown_links.append(app)
            out.append(_app_record(app, ref_id(ref), str(ref.get("description") or app.get("description") or "")))
            continue
        name = str(ref.get("name") or "")
        note = str(ref.get("description") or ref.get("note") or "")
        if not name:
            name = _stored_name(path) if path else url
        row: dict[str, Any] = {"id": ref_id(ref), "name": name, "description": "" if note == name else note, "available": None,
                               "can": ["edit", "replace", "remove"], **({"has": list(dict.fromkeys(str(h.get("name")) for h in ref["has"]))} if ref.get("has") else {})}
        if local_references.is_local(ref):
            here, where = local_references.here(ref), local_references.computers(ref)
            mine = local_references.this_computer() in where
            row.update(kind="folder" if ref.get("type") == "local_folder" else "file", storage="local", available=bool(here) if mine else None,
                       detail=f"{'Folder' if ref.get('type') == 'local_folder' else 'File'} on {', '.join(where)}", elsewhere=not mine)
            if not mine:
                row["can"] = [*row["can"], "locate"]
        elif path:
            target = job_files.place(runtime, path, root)
            inside = runtime.resolve() in target.resolve().parents
            row.update(kind="file", storage="copy" if inside else "project", available=target.is_file())
            if row["available"]:
                row["size"] = target.stat().st_size
            if inside and target.suffix.lower() in IMAGES:
                row["image"] = path
            elif inside:
                row["file"] = str(target.resolve().relative_to(runtime.resolve()))
            row["detail"] = KINDS[row["storage"]] if inside else f"{KINDS['project']} · {path}"
        else:
            row.update(kind="link", storage="link", url=url, detail=KINDS["link"])
        out.append(row)
    for link in links:
        if not any(link is x for x in shown_links):
            out.append(_app_record(link, ref_id(link), str(link.get("description") or "")))
    for log in logs or []:
        out.append({"id": ref_id({"path": log.get("ref")}), "name": log.get("label") or log.get("ref") or "Log", "kind": "log", "storage": "copy",
                    "description": "", "detail": KINDS["log"], "available": None, "can": [], **({"file": log["files"][0]} if log.get("files") else {})})
    return out


def _app_record(link: dict[str, Any], rid: str, description: str) -> dict[str, Any]:
    where = " · ".join(x for x in (str(link.get("provider") or "").capitalize(), str(link.get("detail") or "")) if x)
    return {"id": rid, "name": link.get("title") or link.get("ref") or "", "kind": "app", "storage": "app", "url": link.get("url") or "",
            "description": description, "detail": where, "available": None, "can": ["edit", "remove"]}


def add(job: dict[str, Any], refs: list[dict[str, Any]], description: str = "") -> int:
    """Add `refs` to the job, each once; a source it already has isn't added again. Returns how many were new."""
    local_references.keep_ids(job)
    have = job["reference_artifacts"] = list(job.get("reference_artifacts") or [])
    now, added, named = datetime.now().isoformat(), 0, []
    for ref in refs:
        if known := next((old for old in have if _same_source(ref, old)), None):
            if ref.get("supplies"):  # already here, and now said to be what was missing
                known["supplies"] = _both(known, ref)
                named.append(known)
            continue
        made = {**ref, "added_at": now, **({"description": description, "note": description} if description else {})}
        have.append({**made, "id": ref_id(made)})
        added += 1
    resource_recovery.note(job, [*named, *have[len(have) - added:]])
    return added


def update(job: dict[str, Any], rid: str, *, name: str | None = None, description: str | None = None,
           source: dict[str, Any] | None = None) -> bool:
    """Change a reference's name, description or source in place, keeping its id. False when the job has no such reference."""
    local_references.keep_ids(job)
    for ref in job.get("reference_artifacts") or []:
        if ref_id(ref) != rid:
            continue
        ref["id"] = rid
        if source is not None:
            _note_gone(job, ref)
            ref.pop("has", None)  # that was about the old one
            for key in ("path", "url", "type", "provider", "ref", "name", "locations"):
                ref.pop(key, None)
            ref.update(source)
            ref["added_at"] = datetime.now().isoformat()  # what an earlier plan read is not what is there now
        if name:
            ref["name"] = name
        if description is not None:
            ref["description"] = ref["note"] = description
        if source is not None or description and "supplies" not in ref:  # what the person said it has doesn't change with its name
            resource_recovery.note(job, [ref])
        return True
    for link in _links(job):  # an app's item the job was created from: it has no saved copy
        if ref_id(link) == rid and source is None:
            if description is not None:
                link["description"] = description
            return True
    return False


def locate(job: dict[str, Any], rid: str, source: dict[str, Any]) -> bool:
    """Say where a local reference is on one more computer; its other places, name and description stay."""
    for ref in job.get("reference_artifacts") or []:
        if ref_id(ref) == rid and ref.get("locations") and source.get("locations"):
            ref["id"] = rid
            new = source["locations"]
            ref["locations"] = [x for x in ref["locations"] if x.get("computer") != new[0]["computer"]] + new
            return True
    return False


def _note_gone(job: dict[str, Any], ref: dict[str, Any]) -> None:
    """Remember a source the job's request may still name, so a revised plan isn't sent back to it (`without_removed`)."""
    if not job.get("job_id"):
        return  # the project's own list
    places = [str(x) for x in (ref.get("path"), ref.get("url"), *(loc["path"] for loc in local_references.locations(ref))) if x]
    names = [str(x) for x in (ref.get("name"), _stored_name(str(ref.get("path") or ""))) if x]
    job["removed_references"] = [*(job.get("removed_references") or []), {"places": places, "names": names}]


def without_removed(request: str, job: dict[str, Any]) -> str:
    """The job's saved request without the attachments since removed or replaced. Only the parts Orchestrator wrote are touched."""
    gone = [g for g in job.get("removed_references") or [] if isinstance(g, dict)]
    starts = [at for mark in ("\n## Attachments\n", "\n## Files and folders on a computer\n") if (at := request.find(mark)) >= 0]
    if not gone or not starts:
        return request
    kept = {str(r.get("name") or "") for r in job.get("reference_artifacts") or [] if isinstance(r, dict) and not r.get("added_at")}
    places = {f"`{p}`" for g in gone for p in g.get("places") or []}
    notes = tuple(f"- {n}: " for g in gone for n in g.get("names") or [] if n not in kept)
    said = request[min(starts):].split("\n")
    return request[:min(starts)] + "\n".join(line for line in said if not any(p in line for p in places) and not (notes and line.startswith(notes)))


def remove(job: dict[str, Any], rid: str) -> bool:
    """Take a reference off the job. Its file, document or the app's item stays where it is."""
    links = _links(job)
    refs = job.get("reference_artifacts") or []
    gone = next((r for r in refs if ref_id(r) == rid), None)
    link = _app_link(gone, links) if gone else next((x for x in links if ref_id(x) == rid), None)
    if gone is None and link is None:
        return False
    if link is not None:  # the ticket the job is for stays linked (its comments, status and bugs): only the AI's use of it ends
        link["reference_removed"] = True
    if gone:
        _note_gone(job, gone)
    job["reference_artifacts"] = [r for r in refs if r is not gone and not (link is not None and _app_link(r, links) is link)]
    return True


def _waiting_file(runtime: Path, job_id: str) -> Path:
    return runtime / "state" / "references" / f"{job_id}.json"


def waiting(runtime: Path, job_id: str) -> list[dict[str, Any]]:
    """References added during a run that aren't on the job's record yet."""
    try:
        saved = json.loads(_waiting_file(runtime, job_id).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    return [r for r in saved.get("reference_artifacts") or [] if isinstance(r, dict)]


def wait(runtime: Path, job: dict[str, Any], refs: list[dict[str, Any]], description: str = "") -> int:
    """Keep `refs` for a job that is running. Returns how many were new."""
    from orchestrator import private_files
    known = job.get("reference_artifacts") or []
    fresh = [r for r in refs if r.get("supplies") or not any(_same_source(r, old) for old in known if isinstance(old, dict))]
    counted = 0

    def update_waiting(current: dict[str, Any]) -> dict[str, Any]:
        nonlocal counted
        counted = add(current, fresh, description)
        return current

    path = _waiting_file(runtime, str(job.get("job_id") or ""))
    path.parent.mkdir(parents=True, exist_ok=True)
    private_files.update_json(path, update_waiting, indent=2)
    return counted


def settle(runtime: Path, job: dict[str, Any], job_id: str) -> list[dict[str, Any]]:
    """Put what waited onto the record, ids kept. Call in the job's locked update; give `settled` what this returns once that is saved."""
    have = job.get("reference_artifacts") or []
    held = waiting(runtime, job_id)
    late, named = [], []
    for ref in held:
        known = next((old for old in have if isinstance(old, dict) and _same_source(ref, old)), None)
        if known is None:
            late.append(ref)
        elif ref.get("supplies"):
            known["supplies"] = _both(known, ref)
            named.append(known)
    if late or named:
        local_references.keep_ids(job)
        job["reference_artifacts"] = [*have, *late]
        resource_recovery.note(job, [*named, *late])
    return held


def settled(runtime: Path, job_id: str, before: list[dict[str, Any]]) -> None:
    """Stop holding what was settled; one added since then keeps waiting."""
    from orchestrator import private_files
    if not before:
        return
    done = {ref_id(r) for r in before}
    private_files.update_json(_waiting_file(runtime, job_id), lambda now: {
        **now, "reference_artifacts": [r for r in now.get("reference_artifacts") or [] if ref_id(r) not in done]}, indent=2)


def _project_file(runtime: Path) -> Path:
    return runtime / "references.json"


def of_project(runtime: Path) -> list[dict[str, Any]]:
    """The references saved for every job of the project."""
    try:
        saved = json.loads(_project_file(runtime).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    return [r for r in saved.get("reference_artifacts") or [] if isinstance(r, dict)]


def update_project(runtime: Path, change: Any) -> None:
    from orchestrator import private_files
    private_files.update_json(_project_file(runtime), change, indent=2)


def project_index(runtime: Path, job: dict[str, Any] | None = None) -> str:
    """The project's references for a prompt: what each is for and where it is, never its contents. The job's own are left out."""
    have = [r for r in (job or {}).get("reference_artifacts") or [] if isinstance(r, dict)]
    lines = [f"- {r.get('name') or r.get('path') or r.get('url')}" + (f": {r['description']}" if r.get("description") else "")
             + (f". Found to have: {', '.join(dict.fromkeys(str(h.get('name')) for h in r['has']))}" if r.get("has") else "")
             + (f" (on {' and '.join(local_references.computers(r))}, not open to this job yet: if the work needs it, list it in `required_resources` under that name and "
                "on the tasks that need it, and it is added)"
                if local_references.is_local(r) else f" (`{r.get('path') or r.get('url')}`)")
             for r in of_project(runtime) if not any(_same_source(r, old) for old in have)]
    if not lines:
        return ""
    return "\n## Project references\nSaved for every job of this project. Open one only when this work needs it.\n" + "\n".join(lines) + "\n"


def when_used(job: dict[str, Any], *, running: bool = False, missing: str = "") -> str:
    """What happens with a reference added now. Adding one never restarts, re-plans or reopens anything."""
    status = str(job.get("status") or "")
    if running:
        return "Added. The step running now won't see it; the next one will."
    if status in ("completed", "archived"):
        return "Added. The job stays complete."
    if missing:
        return f"Added. If this is what was missing ({missing}), confirm it at the top of the job to continue."
    if status == "planned":
        return "Added. The plan was made without it: revise the plan if it changes what's needed."
    if status == "review-needed":
        return "Added. It's read if this job is worked on again."
    return "Added. The AI reads it the next time it works on this job."
