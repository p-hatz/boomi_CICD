#!/usr/bin/env python3
"""
Copy a Boomi component to another account, REUSING what already exists there.

Usage:
  migrate.py <component-id> [<src-id>=<tgt-id> ...] [options]

How each referenced component is resolved (in this order):
  1. <src-id>=<tgt-id> on the CLI or in --map-file   -> used as given, never created
  2. Connections                                      -> must be mapped (never copied, never auto-matched)
  3. Found in the TARGET (by its source marker, else exact name + type) -> reused (exactly one match)
  4. Several matches in the target                    -> run stops: map it explicitly
  5. Not in the target                                -> created, only with --recursive

Options:
  --inspect         Show the plan (reuse / create / blockers) and stop. Nothing is created.
  --recursive       Allow creating missing dependencies (depth first).
  --map-file FILE   JSON {"src-id": "tgt-id"}; merged with the CLI pairs.
  --save-map FILE   Write the full src -> tgt listing (yours + reused + newly created).
                    Use the same file for --map-file so re-runs resume without duplicates.
  --folder-id ID    Folder ID in the TARGET account for anything created.
  --folder-name N   Folder in the TARGET by name (e.g. BSP) or by path (e.g. Boomi/BSP).
                    Exactly one match is used; several matches show their absolute paths
                    and ask you to choose. Never creates folders. (Not with --folder-id.)
  --name NAME       Rename the top-level component.
  --update          If the top-level component already exists in the target (exactly one match),
                    push the source as a NEW VERSION of it instead of creating a copy.
                    The update carries an explicit folder (the nominated one, otherwise the folder
                    it is already in), and afterwards the script CHECKS where the component really
                    is and moves it if needed. Reused dependencies are left untouched.
  --force           Create a separate copy of the top-level component even if one already exists.
                    (Not with --update.)
  --no-stamp        Do not record the source version (see below).

Traceability: every component the script creates or updates gets a line appended to its description:
    Source: <source-account>/<component-id> v<source-version>
  An API Service also gets it in its Published Description. Existing description text is kept.
  The line has no timestamp on purpose, so an unchanged source still counts as "no change".
  The same line is how a later run finds its copy again (by this marker first, then by exact name), so a
  component keeps its own name and is updated in place instead of being copied again.

Environment (the target needs its own API token; tokens belong to one account):
  BOOMI_SRC_ACCOUNT, BOOMI_SRC_USER, BOOMI_SRC_TOKEN
  BOOMI_TGT_ACCOUNT, BOOMI_TGT_USER, BOOMI_TGT_TOKEN
  BOOMI_API_BASE       optional (GB: https://api.platform.gb.boomi.com)
  BOOMI_TGT_OVERRIDE   optional, Partner API child account (untested)
"""
import argparse
import json
import os
import re
import sys
import xml.etree.ElementTree as ET

import requests

BNS = "http://api.platform.boomi.com/"
ET.register_namespace("bns", BNS)
ET.register_namespace("xsi", "http://www.w3.org/2001/XMLSchema-instance")

STRIP = ("componentId", "version", "createdDate", "createdBy", "modifiedDate", "modifiedBy",
         "deleted", "currentVersion", "folderName", "folderFullPath", "folderId",
         "copiedFromComponentId", "copiedFromComponentVersion", "branchId", "branchName")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def make_stamp(account, cid, xml_text):
    """Traceability line from the SOURCE component's current revision number."""
    version = ET.fromstring(xml_text.encode("utf-8")).get("version", "?")
    return f"Source: {account}/{cid} v{version}"


def append_text(existing, line):
    existing = (existing or "").rstrip()
    return f"{existing}\n{line}" if existing else line


def apply_stamp(root, line):
    """Every component gets the marker in its description (it is how the next run finds the copy, even if Boomi
    renamed it). An API Service also gets it in its Published Description. True if applied."""
    desc = root.find(f"{{{BNS}}}description")
    if desc is None:
        desc = ET.Element(f"{{{BNS}}}description")
        enc = root.find(f"{{{BNS}}}encryptedValues")
        root.insert(list(root).index(enc) + 1 if enc is not None else 0, desc)
    desc.text = append_text(desc.text, line)
    if root.get("type") == "webservice":
        obj = root.find(f"{{{BNS}}}object")
        ws = obj.find("webservice") if obj is not None else None
        meta = ws.find("metaInfo") if ws is not None else None
        pub = meta.find("description") if meta is not None else None
        if pub is not None:  # unexpected shape: never invent XML the schema might reject
            pub.text = append_text(pub.text, line)
    return True


# ---------------------------------------------------------------- pure logic
def parse_mappings(pairs, map_file):
    mappings = {}
    if map_file and os.path.exists(map_file):
        with open(map_file, encoding="utf-8") as fh:
            mappings.update(json.load(fh))
    for pair in pairs:
        if "=" not in pair:
            sys.exit(f"Bad mapping '{pair}': expected <source-id>=<target-id>")
        src, tgt = pair.split("=", 1)
        mappings[src.strip()] = tgt.strip()
    return mappings


def refs(xml_text, known, own_id):
    """UUIDs in the XML that are neither the component itself nor already resolved."""
    skip = {own_id.lower()} | {k.lower() for k in known}
    return sorted(set(UUID.findall(xml_text.lower())) - skip)


def transform(xml_text, mappings, folder_id=None, name=None, component_id=None, stamp=None):
    """Return (new_xml_bytes, hits, warnings, stamped). No network access."""
    hits = {}
    for src, tgt in mappings.items():
        hits[src] = xml_text.count(src)
        xml_text = xml_text.replace(src, tgt)
    root = ET.fromstring(xml_text.encode("utf-8"))
    for attr in STRIP:
        root.attrib.pop(attr, None)
    if folder_id:
        root.set("folderId", folder_id)
    if name:
        root.set("name", name)
    if component_id:
        root.set("componentId", component_id)
    stamped = apply_stamp(root, stamp) if stamp else False
    warnings = []
    enc = root.find(f"{{{BNS}}}encryptedValues")
    if enc is not None and len(enc):
        warnings.append("has encrypted fields (passwords etc.); masked in GET output and NOT "
                        "portable: re-enter them on the target")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True), hits, warnings, stamped


# ------------------------------------------------------------------- Boomi API
class UpdateError(Exception):
    pass


class Api:
    def __init__(self, base, account, user, token, override=None):
        self.base, self.account, self.override = base.rstrip("/"), account, override
        self.s = requests.Session()
        self.s.auth = (user if user.startswith("BOOMI_TOKEN.") else "BOOMI_TOKEN." + user, token)

    def _call(self, method, path, **kw):
        if self.override:
            url = f"{self.base}/partner/api/rest/v1/{self.account}/{path}"
            kw["params"] = {**kw.get("params", {}), "overrideAccount": self.override}
        else:
            url = f"{self.base}/api/rest/v1/{self.account}/{path}"
        return self.s.request(method, url, timeout=60, **kw)

    def get_xml(self, cid):
        r = self._call("GET", f"Component/{cid}", headers={"Accept": "application/xml"})
        if not r.ok:
            sys.exit(f"GET Component/{cid} failed: {r.status_code}\n{r.text}")
        return r.text

    def get_meta(self, cid):
        """ComponentMetadata dict, or None if the ID is not a visible, live component."""
        r = self._call("GET", f"ComponentMetadata/{cid}", headers={"Accept": "application/json"})
        if not r.ok:
            return None
        meta = r.json()
        return None if str(meta.get("deleted")).lower() == "true" else meta

    def component_state(self, cid):
        """'ok' | 'deleted' | 'missing'. Anything else (auth, rate limit, outage) stops the run."""
        r = self._call("GET", f"ComponentMetadata/{cid}", headers={"Accept": "application/json"})
        if r.status_code in (400, 404):
            return "missing"
        if not r.ok:
            sys.exit(f"Could not check component {cid}: {r.status_code}\n{r.text}")
        return "deleted" if str(r.json().get("deleted")).lower() == "true" else "ok"

    def find_by_name(self, name, ctype):
        """Live, current components in THIS account with this exact name and type."""
        def eq(prop, val):
            return {"operator": "EQUALS", "property": prop, "argument": [val]}
        body = {"QueryFilter": {"expression": {"operator": "and", "nestedExpression": [
            eq("name", name), eq("type", ctype), eq("currentVersion", "true"), eq("deleted", "false")]}}}
        r = self._call("POST", "ComponentMetadata/query", json=body, headers={"Accept": "application/json"})
        if not r.ok:
            sys.exit(f"ComponentMetadata query failed: {r.status_code}\n{r.text}")
        result = r.json().get("result", [])
        return [result] if isinstance(result, dict) else result

    def find_folders(self, name):
        """Live folders in THIS account with this exact name (paged)."""
        body = {"QueryFilter": {"expression": {"operator": "and", "nestedExpression": [
            {"operator": "EQUALS", "property": "name", "argument": [name]},
            {"operator": "EQUALS", "property": "deleted", "argument": ["false"]}]}}}
        hdr = {"Accept": "application/json"}
        r = self._call("POST", "Folder/query", json=body, headers=hdr)
        out = []
        while True:
            if not r.ok:
                sys.exit(f"Folder query failed: {r.status_code}\n{r.text}")
            data = r.json()
            result = data.get("result", [])
            out += [result] if isinstance(result, dict) else result
            if not data.get("queryToken"):
                return out
            r = self._call("POST", "Folder/queryMore", data=data["queryToken"],
                           headers={**hdr, "Content-Type": "text/plain"})

    def create(self, xml_bytes):
        r = self._call("POST", "Component", data=xml_bytes,
                       headers={"Content-Type": "application/xml", "Accept": "application/xml"})
        if not r.ok:
            sys.exit(f"POST Component failed: {r.status_code}\n{r.text}")
        root = ET.fromstring(r.content)
        self.last_name = root.get("name")          # Boomi may have appended a number to the name
        return root.get("componentId"), root.get("version")

    def find_marked(self, name, ctype, marker):
        """Live components of this type whose name starts with `name` (Boomi may have appended a number) and whose
        description carries the source marker 'Source: <account>/<id>'. Finds an earlier run's copy even if renamed."""
        def cond(op, prop, val):
            return {"operator": op, "property": prop, "argument": [val]}
        body = {"QueryFilter": {"expression": {"operator": "and", "nestedExpression": [
            cond("LIKE", "name", (name or "").replace("%", "") + "%"), cond("EQUALS", "type", ctype),
            cond("EQUALS", "currentVersion", "true"), cond("EQUALS", "deleted", "false")]}}}
        r = self._call("POST", "ComponentMetadata/query", json=body, headers={"Accept": "application/json"})
        if not r.ok:
            return []
        result = r.json().get("result", [])
        result = [result] if isinstance(result, dict) else result
        found = []
        for hit in result[:50]:
            root = ET.fromstring(self.get_xml(hit["componentId"]).encode("utf-8"))
            desc = root.find(f"{{{BNS}}}description")
            lines = [ln.strip() for ln in ((desc.text or "") if desc is not None else "").splitlines()]
            if any(ln == marker or ln.startswith(marker + " ") for ln in lines):
                found.append(hit)
        return found

    def find_deleted(self, name, ctype):
        """Soft-deleted components with this exact name and type. Boomi keeps a deleted component's name reserved,
        so creating a new one with that name would be given a number."""
        def eq(prop, val):
            return {"operator": "EQUALS", "property": prop, "argument": [val]}
        body = {"QueryFilter": {"expression": {"operator": "and", "nestedExpression": [
            eq("name", name), eq("type", ctype), eq("currentVersion", "true"), eq("deleted", "true")]}}}
        r = self._call("POST", "ComponentMetadata/query", json=body, headers={"Accept": "application/json"})
        if not r.ok:
            return []
        result = r.json().get("result", [])
        return [result] if isinstance(result, dict) else result

    def restore(self, cid):
        """Bring a deleted component back: same ID, same name, NOT a new component (ComponentMetadata create with the
        deleted component's ID). The component is checked afterwards; nothing is assumed."""
        r = self._call("POST", "ComponentMetadata", json={"componentId": cid}, headers={"Accept": "application/json"})
        if not r.ok:
            sys.exit(f"Restoring deleted component {cid} failed: {r.status_code}\n{r.text}")
        if self.get_meta(cid) is None:
            sys.exit(f"Component {cid} is still deleted after the restore request.")

    def update(self, cid, xml_bytes):
        """Full update of an existing component; the platform saves it as a new version."""
        r = self._call("POST", f"Component/{cid}", data=xml_bytes,
                       headers={"Content-Type": "application/xml", "Accept": "application/xml"})
        if not r.ok:
            raise UpdateError(f"{r.status_code} {r.text}")
        root = ET.fromstring(r.content)
        return root.get("componentId"), root.get("version")

    def move(self, cid, folder_id):
        """Move a component to another folder (ComponentMetadata update; not a new version)."""
        r = self._call("POST", f"ComponentMetadata/{cid}", json={"componentId": cid, "folderId": folder_id},
                       headers={"Accept": "application/json"})
        if not r.ok:
            sys.exit(f"Moving {cid} to folder {folder_id} failed: {r.status_code}\n{r.text}")


# ------------------------------------------------------------------- workflow
def prune_stale(tgt, mappings):
    """Forget mappings whose TARGET component was deleted or no longer exists (edits the dict in place).
    Returns [(source_id, target_id, state)] so the caller can report what was dropped."""
    stale = []
    for src_id, tgt_id in list(mappings.items()):
        state = tgt.component_state(tgt_id)
        if state != "ok":
            stale.append((src_id, tgt_id, state))
            del mappings[src_id]
    return stale


def _marker(src, cid):
    return f"Source: {src.account}/{cid}" if getattr(src, "account", None) else None


def renamed_note(api, xml_bytes):
    """Boomi appends a number when a name is already taken. Say so: it is why name matching alone loses the copy."""
    got, want = getattr(api, "last_name", None), ET.fromstring(xml_bytes).get("name")
    if got and want and got != want:
        return (f"Boomi created '{got}' instead of '{want}' because that name is already in use in the target "
                f"(a deleted component can still hold a name). Later runs find it by its source marker.")
    return None


def lookup_target(tgt, meta, prefer_folder=None, marker=None):
    """Return (kind, value, hit): kind is none | one | many.
    A copy made by an earlier run is found by its source marker first (Boomi may have renamed it),
    then by exact name and type."""
    hits = None
    if marker and hasattr(tgt, "find_marked"):
        hits = tgt.find_marked(meta.get("name"), meta.get("type"), marker) or None
    if hits is None:
        hits = tgt.find_by_name(meta.get("name"), meta.get("type"))
    if prefer_folder and len(hits) > 1:  # several matches: one inside the nominated folder wins
        inside = [h for h in hits if h.get("folderId") == prefer_folder]
        if len(inside) == 1:
            hits = inside
    if not hits:
        return "none", None, None
    if len(hits) == 1:
        return "one", hits[0]["componentId"], hits[0]
    return "many", [h["componentId"] for h in hits], None


def _revivable(tgt, meta):
    """The one deleted component that holds this exact name and type, if any (several: ambiguous, so none)."""
    if not hasattr(tgt, "find_deleted"):
        return None
    hits = tgt.find_deleted(meta.get("name"), meta.get("type"))
    return hits[0] if len(hits) == 1 else None


def plan(src, tgt, root, mappings, folder_id=None, restore_deleted=False):
    """Walk the dependency tree once. Nothing is created or restored here.
    With restore_deleted, a missing component whose name is held by a deleted one is planned as a RESTORE + update."""
    p = {"order": [], "reuse": {}, "missing": {}, "ambiguous": {}, "xml": {}, "meta": {}, "restore": {},
         "root_existing": None, "root_existing_hit": None, "folder_id": folder_id, "stale": []}
    p["stale"] = prune_stale(tgt, mappings)   # a mapping to a deleted target component would make the API reject the XML
    root_meta = src.get_meta(root)
    if not root_meta:
        sys.exit(f"{root} is not a live component in the source account")
    p["meta"][root] = root_meta
    kind, val, hit = lookup_target(tgt, root_meta, folder_id, marker=_marker(src, root))
    if kind == "one":
        p["root_existing"], p["root_existing_hit"] = val, hit
    elif kind == "many":
        p["ambiguous"][root] = (root_meta.get("name"), val)
    elif restore_deleted:
        dead = _revivable(tgt, root_meta)
        if dead:
            p["restore"][root] = dead

    seen = set()

    def walk(cid):
        seen.add(cid)
        xml = src.get_xml(cid)
        p["xml"][cid] = xml
        own = ET.fromstring(xml.encode("utf-8")).get("componentId", "")
        for ref in refs(xml, list(mappings) + list(p["reuse"]), own):
            if ref in mappings or ref in p["reuse"] or ref in seen:
                continue
            meta = src.get_meta(ref)
            if not meta:
                continue  # not a component we can see: leave the value alone
            p["meta"][ref] = meta
            if meta.get("type") == "connector-settings":
                p["missing"][ref] = meta.get("name")
                continue
            kind, val, _ = lookup_target(tgt, meta, folder_id, marker=_marker(src, ref))
            if kind == "one":
                p["reuse"][ref] = val
            elif kind == "many":
                p["ambiguous"][ref] = (meta.get("name"), val)
            else:
                if restore_deleted:
                    dead = _revivable(tgt, meta)
                    if dead:
                        p["restore"][ref] = dead
                walk(ref)
        p["order"].append(cid)

    walk(root)
    return p


def show_plan(p, root):
    def label(cid):
        m = p["meta"].get(cid, {})
        return f"{m.get('type', '?'):<20} {m.get('name', '?')}"

    if p.get("stale"):
        print("STALE MAPPINGS IGNORED (the target component is deleted or missing):")
        for src_id, tgt_id, state in p["stale"]:
            print(f"  {src_id} -> {tgt_id}  [{state}]")
    if p["root_existing"]:
        hit = p["root_existing_hit"] or {}
        print(f"TOP-LEVEL ALREADY EXISTS in target: {label(root)} -> {p['root_existing']}"
              f"   (folder: {hit.get('folderName', '?')})")
        if p.get("folder_id") and hit.get("folderId") != p["folder_id"]:
            print(f"  not in the nominated folder ({p.get('folder_path') or p['folder_id']}): "
                  f"--update will MOVE it there")
    if p.get("restore"):
        print("RESTORE (deleted components that still hold the name; brought back, then updated):")
        for cid, dead in p["restore"].items():
            print(f"  {label(cid)}  {cid} -> {dead.get('componentId')}")
    if p["reuse"]:
        print("REUSE (found in target by exact name + type):")
        for cid, tid in p["reuse"].items():
            print(f"  {label(cid)}  {cid} -> {tid}")
    if p["order"]:
        print("CREATE (in this order):")
        for cid in p["order"]:
            note = "   <- exists in target: --update = new version, --force = separate copy" \
                if cid == root and p["root_existing"] else ""
            print(f"  {label(cid)}  {cid}{note}")
    if p["missing"]:
        print("BLOCKED - connections need a mapping (never copied):")
        for cid, name in p["missing"].items():
            print(f"  {cid}=<target-connection-id>    # {name}")
    if p["ambiguous"]:
        print("BLOCKED - several matches in target; map one explicitly:")
        for cid, (name, ids) in p["ambiguous"].items():
            print(f"  {cid}=<one of: {', '.join(ids)}>    # {name}")


def resolve_folder(tgt, spec):
    """Turn --folder-name into a folder ID in the target; ask the user if it is ambiguous."""
    want = spec.strip("/")
    hits = tgt.find_folders(want.split("/")[-1])
    if "/" in want:  # a path was given: keep only folders whose absolute path matches it
        hits = [h for h in hits if h.get("fullPath") == want or str(h.get("fullPath", "")).endswith("/" + want)]
    if not hits:
        sys.exit(f"No folder matching '{spec}' in the target account (folders are never created).")
    hits.sort(key=lambda h: h.get("fullPath", ""))
    if len(hits) == 1:
        print(f"Using folder: {hits[0].get('fullPath')}")
        return hits[0]["id"], hits[0].get("fullPath")
    print(f"{len(hits)} folders match '{spec}':")
    for i, h in enumerate(hits, 1):
        print(f"  {i}. {h.get('fullPath')}")
    if not sys.stdin.isatty():
        sys.exit("Several folders match and there is no terminal to ask. "
                 "Re-run with --folder-id, or a fuller path in --folder-name.")
    while True:
        answer = input("Choose a folder number (q to quit): ").strip().lower()
        if answer in ("q", "quit"):
            sys.exit("Aborted; nothing created.")
        if answer.isdigit() and 1 <= int(answer) <= len(hits):
            chosen = hits[int(answer) - 1]
            print(f"Using folder: {chosen.get('fullPath')}")
            return chosen["id"], chosen.get("fullPath")
        print("Invalid choice.")


def ensure_folder(tgt, cid, desired, label=None):
    """Check where the component REALLY is and move it if needed. Never trusts a call's success."""
    if not desired:
        return
    meta = tgt.get_meta(cid) or {}
    if meta.get("folderId") == desired:
        return
    print(f"component is in '{meta.get('folderName', '?')}', moving it to {label or desired}")
    tgt.move(cid, desired)
    meta = tgt.get_meta(cid) or {}
    if meta.get("folderId") != desired:
        sys.exit(f"WARNING: {cid} is still in '{meta.get('folderName', '?')}' after the move. "
                 f"Move it by hand in the UI.")
    print(f"moved to {label or desired}")


def need(name):
    value = os.environ.get(name)
    if not value:
        sys.exit(f"Missing environment variable {name}")
    return value


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("component_id")
    ap.add_argument("mappings", nargs="*")
    ap.add_argument("--map-file")
    ap.add_argument("--save-map")
    ap.add_argument("--inspect", action="store_true")
    ap.add_argument("--recursive", action="store_true")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--update", action="store_true")
    mode.add_argument("--force", action="store_true")
    folder = ap.add_mutually_exclusive_group()
    folder.add_argument("--folder-id")
    folder.add_argument("--folder-name")
    ap.add_argument("--name")
    ap.add_argument("--no-stamp", action="store_true")
    args = ap.parse_args()

    base = os.environ.get("BOOMI_API_BASE", "https://api.boomi.com")
    src = Api(base, need("BOOMI_SRC_ACCOUNT"), need("BOOMI_SRC_USER"), need("BOOMI_SRC_TOKEN"))
    tgt = Api(base, need("BOOMI_TGT_ACCOUNT"),
              os.environ.get("BOOMI_TGT_USER") or need("BOOMI_SRC_USER"),
              os.environ.get("BOOMI_TGT_TOKEN") or need("BOOMI_SRC_TOKEN"),
              os.environ.get("BOOMI_TGT_OVERRIDE"))

    mappings = parse_mappings(args.mappings, args.map_file)
    cli_keys = {p.split("=", 1)[0].strip() for p in args.mappings}

    def save():
        if args.save_map:
            with open(args.save_map, "w", encoding="utf-8") as fh:
                json.dump(mappings, fh, indent=2)

    root = args.component_id
    folder_path = None
    if args.folder_name:  # resolved first so the plan can tell you what will move
        args.folder_id, folder_path = resolve_folder(tgt, args.folder_name)
    p = plan(src, tgt, root, mappings, args.folder_id)
    p["folder_path"] = folder_path
    show_plan(p, root)
    if args.inspect:
        return
    if p["missing"] or p["ambiguous"]:
        sys.exit("Nothing created: resolve the blocked items above and re-run.")

    mappings.update(p["reuse"])
    if p["root_existing"] and not (args.force or args.update):
        mappings[root] = p["root_existing"]
        save()
        print("Top-level component already exists in the target. Nothing done.\n"
              "  --update  push a new version of it\n"
              "  --force   create a separate copy")
        return
    updating = bool(args.update and p["root_existing"])
    if updating:
        mappings[root] = p["root_existing"]
    if len(p["order"]) > 1 and not args.recursive:
        sys.exit("Dependencies would have to be created: add --recursive, or map/create them first.")
    save()

    existing_folder = (p["root_existing_hit"] or {}).get("folderId")
    desired = args.folder_id or existing_folder      # where the updated component must end up
    used = set()
    for cid in p["order"]:
        is_update = updating and cid == root
        kind = p["meta"].get(cid, {}).get("type", "?")
        stamp = None if args.no_stamp else make_stamp(src.account, cid, p["xml"][cid])
        keep_name = (p["root_existing_hit"] or {}).get("name") if is_update else None   # an update keeps the copy's own name
        new_xml, hits, warnings, stamped = transform(
            p["xml"][cid], mappings,
            desired if is_update else args.folder_id,       # updates carry an explicit folder
            (args.name or keep_name) if cid == root else None,
            p["root_existing"] if is_update else None,
            stamp)
        used.update(k for k, n in hits.items() if n)
        for w in warnings:
            print(f"WARNING {cid}: {w}")
        if stamped:
            print(f"  description: {stamp}")
        if is_update:
            rejected = None
            try:
                new_id, version = tgt.update(p["root_existing"], new_xml)
                print(f"updated {cid} -> {new_id} (now v{version}) [{kind}]")
            except UpdateError as e:
                new_id, rejected = p["root_existing"], str(e)
                print(f"WARNING update not accepted (often 'no material change'): {e}")
            ensure_folder(tgt, p["root_existing"], desired, folder_path if args.folder_id else None)
            if rejected:
                mappings[cid] = new_id
                save()
                sys.exit(1)
        else:
            new_id, version = tgt.create(new_xml)
            print(f"created {cid} -> {new_id} (v{version}) [{kind}]")
            note = renamed_note(tgt, new_xml)
            if note:
                print(f"WARNING {note}")
        mappings[cid] = new_id
        save()
    for k in sorted(cli_keys - used):
        print(f"WARNING: mapping {k} was never found in any component")


if __name__ == "__main__":
    main()
