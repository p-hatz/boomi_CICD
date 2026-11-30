#!/usr/bin/env python3
"""
CI/CD runner. One manifest (YAML, kept in Git) describes a release; this script promotes it:

  1. migrate  copy each listed component from the source account into the target account
              (create it, or push a new version if it already exists), reusing what the target has
  2. deploy   package and deploy what changed to the target environment
  3. apim     API Management: attach plans and an authentication source to the deployed API,
              and subscribe applications to it

  pip install requests pyyaml
  python3 pipeline.py release.yml --plan                       # read-only: show what would happen
  python3 pipeline.py release.yml --apply                      # do it
  python3 pipeline.py release.yml --apply --phases apim        # just one phase
  python3 pipeline.py release.yml --apply --report out.json --write-keys keys.json

Credentials come from the environment (never from the manifest). An API token belongs to one account:
  BOOMI_SRC_USER  BOOMI_SRC_TOKEN      source account
  BOOMI_TGT_USER  BOOMI_TGT_TOKEN      target account
  BOOMI_API_BASE                       optional (GB: https://api.platform.gb.boomi.com)

Exit codes: 0 ok | 1 error | 2 blocked (a human decision is needed: unmapped connection, ambiguous match...)

Everything is idempotent: running the same manifest twice changes nothing the second time.
Never interactive: anything ambiguous stops the run instead of asking.
"""
import argparse
import json
import os
import re
import stat
import sys
import time

import requests
import yaml

import deploy
import migrate

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
API_TYPES = {"webservice", "webservice.external"}
DEPLOY_MODES = ("changed", "always", "never")
PHASES = ("migrate", "deploy", "apim")


class PipelineError(Exception):
    """Something is wrong: the run stops (exit 1)."""


class Blocked(PipelineError):
    """A human decision is needed (exit 2)."""


class GqlError(PipelineError):
    def __init__(self, messages, codes=()):
        super().__init__("; ".join(messages))
        self.messages, self.codes = list(messages), list(codes)


def guard(fn, *args, **kw):
    """migrate.py / deploy.py helpers stop with sys.exit(message); turn that into a PipelineError."""
    try:
        return fn(*args, **kw)
    except SystemExit as exc:
        raise PipelineError(str(exc.code)) from None


def log(msg=""):
    print(msg, flush=True)


def mask(secret):
    return (secret[:4] + "..." + secret[-2:]) if secret and len(secret) > 8 else "****"


# ------------------------------------------------------------------------------ manifest
def validate_manifest(m):
    errs = []

    def uid(v, where):
        if not (isinstance(v, str) and UUID_RE.match(v)):
            errs.append(f"{where}: '{v}' is not a lowercase UUID")

    def uid_list(v, where):
        if not isinstance(v, list):
            errs.append(f"{where}: must be a list")
            return []
        for i, x in enumerate(v):
            uid(x, f"{where}[{i}]")
        return v

    if not isinstance(m, dict):
        return ["the manifest must be a YAML mapping"]
    for sec in ("source", "target"):
        sect = m.get(sec)
        if not isinstance(sect, dict) or not isinstance(sect.get("account"), str) or not sect.get("account"):
            errs.append(f"{sec}.account is required")
    t = m.get("target") if isinstance(m.get("target"), dict) else {}
    if t.get("folder") and t.get("folder_id"):
        errs.append("target: use folder or folder_id, not both")
    if bool(t.get("environment")) == bool(t.get("environment_id")):
        errs.append("target: set exactly one of environment (name) or environment_id")

    ids = []
    comps = m.get("components")
    if not isinstance(comps, list) or not comps:
        errs.append("components: a non-empty list is required")
    else:
        for i, c in enumerate(comps):
            if not isinstance(c, dict):
                errs.append(f"components[{i}]: must be a mapping with an id")
                continue
            uid(c.get("id"), f"components[{i}].id")
            ids.append(c.get("id"))
            if c.get("deploy", "changed") not in DEPLOY_MODES:
                errs.append(f"components[{i}].deploy: must be one of {', '.join(DEPLOY_MODES)}")
        dup = {x for x in ids if ids.count(x) > 1}
        if dup:
            errs.append(f"components: duplicate ids {sorted(dup)}")

    maps = m.get("mappings") or {}
    if not isinstance(maps, dict):
        errs.append("mappings: must be a mapping of source id to target id")
    else:
        for k, v in maps.items():
            uid(k, "mappings key")
            uid(v, f"mappings[{k}]")

    apim = m.get("apim") or []
    if not isinstance(apim, list):
        errs.append("apim: must be a list")
        apim = []
    for i, e in enumerate(apim):
        w = f"apim[{i}]"
        if not isinstance(e, dict):
            errs.append(f"{w}: must be a mapping")
            continue
        uid(e.get("component"), f"{w}.component")
        if e.get("component") not in ids:
            errs.append(f"{w}.component: must be one of the ids listed under components")
        plans = uid_list(e.get("plans", []), f"{w}.plans")
        uid_list(e.get("required_roles", []), f"{w}.required_roles")
        if e.get("auth_source") is not None:
            uid(e.get("auth_source"), f"{w}.auth_source")
        if e.get("keyless_plan") is not None:
            uid(e.get("keyless_plan"), f"{w}.keyless_plan")
            if e["keyless_plan"] not in plans:
                errs.append(f"{w}.keyless_plan: must also be listed in plans")
        for j, s in enumerate(e.get("subscriptions", []) or []):
            if not isinstance(s, dict):
                errs.append(f"{w}.subscriptions[{j}]: must be a mapping")
                continue
            uid(s.get("application"), f"{w}.subscriptions[{j}].application")
            uid(s.get("plan"), f"{w}.subscriptions[{j}].plan")
            if s.get("plan") not in plans:
                errs.append(f"{w}.subscriptions[{j}].plan: must also be listed in plans")
    return errs


def load_manifest(path):
    with open(path, encoding="utf-8") as fh:
        m = yaml.safe_load(fh)
    errs = validate_manifest(m)
    if errs:
        raise PipelineError("manifest problems:\n  - " + "\n  - ".join(errs))
    m.setdefault("release", os.path.splitext(os.path.basename(path))[0])
    m["mappings"] = dict(m.get("mappings") or {})
    opts = m.get("options") or {}
    m["options"] = {"create_dependencies": bool(opts.get("create_dependencies", True)),
                    "deploy_paused": bool(opts.get("deploy_paused", False))}
    for c in m["components"]:
        c.setdefault("deploy", "changed")
    norm = []
    for e in m.get("apim") or []:
        norm.append({"component": e["component"], "plans": list(e.get("plans") or []),
                     "keyless_plan": e.get("keyless_plan"), "auth_source": e.get("auth_source"),
                     "required_roles": list(e.get("required_roles") or []),
                     "exclusive": bool(e.get("exclusive", False)),
                     "create_if_missing": bool(e.get("create_if_missing", False)),
                     "subscriptions": [{"application": s["application"], "plan": s["plan"]}
                                       for s in (e.get("subscriptions") or [])]})
    m["apim"] = norm
    return m


# ------------------------------------------------------------------------------ GraphQL (API Management)
Q_FIELDS = ("id component { id name type } authSource { id name } keylessPlan { id name } "
            "plans { id name status } requiredRoles { id name } "
            "subscriptions { apiKeyId status application { id name } plan { id name } }")
Q_FROM = "query($e: ID!, $c: ID!) { deployedApiFrom(environmentId: $e, componentId: $c) { " + Q_FIELDS + " } }"
Q_PLANS = "query { deployedApiPlans { id name status } }"
Q_APPS = "query { deployedApiApplications { id name status } }"
Q_AUTH = "query { authSources { id name } }"
M_CREATE = "mutation($d: DeployedApiCreateInput!) { deployedApiCreate(deployedApi: $d) { id } }"
M_UPDATE = "mutation($d: DeployedApiInput!) { deployedApiUpdate(deployedApi: $d) { id } }"
M_SUB_CREATE = ("mutation($s: DeployedApiSubscriptionCreateInput!) "
                "{ deployedApiSubscriptionCreate(deployedApiSubscription: $s) { apiKeyId status } }")
M_SUB_UPDATE = ("mutation($s: DeployedApiSubscriptionUpdateInput!) "
                "{ deployedApiSubscriptionUpdate(deployedApiSubscription: $s) { apiKeyId status } }")
NOT_FOUND = re.compile(r"not\s+found|does\s+not\s+exist|no\s+deployed|not\s+deployed|no\s+such", re.I)


class Gql:
    """Boomi API Gateway GraphQL client. A JWT (valid ~5 minutes) is fetched with the account's API token."""

    def __init__(self, base, account, user, token, session=None, sleep=time.sleep, clock=time.monotonic):
        self.base, self.account = base.rstrip("/"), account
        self.auth = (user if user.startswith("BOOMI_TOKEN.") else "BOOMI_TOKEN." + user, token)
        self.s, self.sleep, self.clock = session or requests.Session(), sleep, clock
        self._tok, self._t0 = None, 0.0

    def _jwt(self, force=False):
        if force or not self._tok or self.clock() - self._t0 > 240:
            r = self.s.get(f"{self.base}/auth/jwt/generate/{self.account}", auth=self.auth, timeout=60)
            if not r.ok:
                raise PipelineError(f"could not get a GraphQL token: HTTP {r.status_code}")
            body, tok = r.text.strip(), r.text.strip()
            if body.startswith("{"):
                d = r.json()
                tok = d.get("jwt") or d.get("token") or d.get("access_token") or ""
            self._tok, self._t0 = tok.strip('"'), self.clock()
            if not self._tok:
                raise PipelineError("the GraphQL token response was empty")
        return self._tok

    def run(self, query, variables=None):
        refreshed = False
        for attempt in range(6):
            r = self.s.post(f"{self.base}/graphql", json={"query": query, "variables": variables or {}},
                            headers={"Authorization": f"Bearer {self._jwt()}"}, timeout=60)
            if r.status_code == 401 and not refreshed:
                self._jwt(force=True)
                refreshed = True
                continue
            if r.status_code == 429 or r.status_code >= 500:   # rate limited / transient: back off
                self.sleep(min(2 ** attempt, 30))
                continue
            if not r.ok:
                raise PipelineError(f"GraphQL HTTP {r.status_code}: {r.text[:300]}")
            data = r.json()
            if data.get("errors"):
                raise GqlError([e.get("message", "?") for e in data["errors"]],
                               [(e.get("extensions") or {}).get("errorCode") for e in data["errors"]])
            return data.get("data") or {}
        raise PipelineError("GraphQL: gave up after repeated 429/5xx responses")


def find_deployed_api(gql, env_id, component_id):
    """The deployed API for this component in this environment, or None if it is not deployed there."""
    try:
        return gql.run(Q_FROM, {"e": env_id, "c": component_id}).get("deployedApiFrom")
    except GqlError as exc:
        if NOT_FOUND.search(str(exc)):
            return None
        raise


def _ids(items):
    return [x["id"] for x in (items or []) if x]


def apim_diff(cur, e):
    """What must change on the deployed API `cur` (None = not deployed yet) to match manifest entry `e`."""
    cur = cur or {}
    cur_plans, cur_kl = _ids(cur.get("plans")), (cur.get("keylessPlan") or {}).get("id")
    have = cur_plans + ([cur_kl] if cur_kl and cur_kl not in cur_plans else [])
    inp = {}
    if e["plans"]:
        new = list(e["plans"]) if e["exclusive"] else have + [p for p in e["plans"] if p not in have]
        if set(new) != set(have):
            inp["planIds"] = new
    if e.get("keyless_plan") and e["keyless_plan"] != cur_kl:
        inp["keylessPlanId"] = e["keyless_plan"]
    if e.get("auth_source") and e["auth_source"] != (cur.get("authSource") or {}).get("id"):
        inp["authSourceId"] = e["auth_source"]
    if e["required_roles"]:
        have_roles = _ids(cur.get("requiredRoles"))
        new_roles = list(e["required_roles"]) if e["exclusive"] else have_roles + [r for r in e["required_roles"] if r not in have_roles]
        if set(new_roles) != set(have_roles):
            inp["requiredRoles"] = new_roles
    subs = cur.get("subscriptions") or []
    create, update = [], []
    for s in e["subscriptions"]:
        mine = [x for x in subs if (x.get("application") or {}).get("id") == s["application"]]
        if not mine:
            create.append(s)
        elif not any((x.get("plan") or {}).get("id") == s["plan"] for x in mine):
            update.append((mine[0]["apiKeyId"], s))
    return {"input": inp, "sub_create": create, "sub_update": update}


def describe_diff(d):
    parts = [f"set {k}" for k in d["input"]]
    parts += [f"subscribe application {s['application'][:8]}... to plan {s['plan'][:8]}..." for s in d["sub_create"]]
    parts += [f"move application {s['application'][:8]}... to plan {s['plan'][:8]}..." for _, s in d["sub_update"]]
    return parts or ["no change"]


def validate_apim_ids(gql, entries):
    """Fail early (in plan) if a plan / application / authentication source ID does not exist in the target."""
    if not entries:
        return [], []
    plans = {p for e in entries for p in e["plans"] + [s["plan"] for s in e["subscriptions"]]}
    apps = {s["application"] for e in entries for s in e["subscriptions"]}
    auth = {e["auth_source"] for e in entries if e.get("auth_source")}
    problems, notes = [], []
    if plans:
        have = {p["id"] for p in gql.run(Q_PLANS).get("deployedApiPlans") or []}
        problems += [f"plan {p} does not exist in the target" for p in sorted(plans - have)]
    if apps:
        have = {a["id"] for a in gql.run(Q_APPS).get("deployedApiApplications") or []}
        problems += [f"application {a} does not exist in the target" for a in sorted(apps - have)]
    if auth:
        try:
            have = {a["id"] for a in gql.run(Q_AUTH).get("authSources") or []}
            problems += [f"authentication source {a} does not exist in the target" for a in sorted(auth - have)]
        except GqlError as exc:
            notes.append(f"could not verify authentication source IDs up front ({exc}); they are checked on apply")
    return problems, notes


# ------------------------------------------------------------------------------ context
class Ctx:
    pass


def need(name):
    value = os.environ.get(name)
    if not value:
        raise PipelineError(f"missing environment variable {name}")
    return value


def make_clients(m):
    base = os.environ.get("BOOMI_API_BASE", "https://api.boomi.com")
    su, st, tu, tt = need("BOOMI_SRC_USER"), need("BOOMI_SRC_TOKEN"), need("BOOMI_TGT_USER"), need("BOOMI_TGT_TOKEN")
    acct = m["target"]["account"]
    return (migrate.Api(base, m["source"]["account"], su, st), migrate.Api(base, acct, tu, tt),
            deploy.Api(base, acct, tu, tt), Gql(base, acct, tu, tt))


def resolve_folder(tgt, t):
    if t.get("folder_id"):
        return t["folder_id"], t["folder_id"]
    path = (t.get("folder") or "").strip("/")
    if not path:
        return None, None
    found = guard(tgt.find_folders, path.split("/")[-1])
    hits = [h for h in found if h.get("fullPath") == path]
    if len(hits) != 1:
        raise PipelineError(f"target.folder '{path}' matched {len(hits)} folders (the exact absolute path is required). "
                            f"Folders named '{path.split('/')[-1]}': {sorted(h.get('fullPath', '') for h in found) or 'none'}")
    return hits[0]["id"], hits[0]["fullPath"]


def prepare(m, clients):
    ctx = Ctx()
    ctx.m, (ctx.src, ctx.tgt, ctx.dep, ctx.gql) = m, clients
    ctx.folder_id, ctx.folder_path = resolve_folder(ctx.tgt, m["target"])
    t = m["target"]
    ctx.env = ({"id": t["environment_id"], "name": t["environment_id"]} if t.get("environment_id")
               else guard(deploy.resolve_environment, ctx.dep, t["environment"]))
    bad = []
    for s, tid in m["mappings"].items():
        state = guard(ctx.tgt.component_state, tid)
        if state != "ok":
            bad.append(f"{s} -> {tid} [{state}]")
    if bad:
        raise PipelineError("mappings point at target components that are deleted or missing; fix the manifest:\n  "
                            + "\n  ".join(bad))
    ctx.meta = {}
    for c in m["components"]:
        meta = ctx.src.get_meta(c["id"])
        if not meta:
            raise PipelineError(f"component {c['id']} is not a live component in the source account")
        if c.get("name") and c["name"] != meta.get("name"):
            raise PipelineError(f"component {c['id']} is called '{meta.get('name')}' in the source, "
                                f"but the manifest says '{c['name']}'. Wrong ID?")
        ctx.meta[c["id"]] = meta
    return ctx


# ------------------------------------------------------------------------------ plan (read-only)
def plan_release(ctx):
    m, comps = ctx.m, ctx.m["components"]
    rows, blocked, by_id = [], [], {}
    for i, c in enumerate(comps):
        cid = c["id"]
        p = guard(migrate.plan, ctx.src, ctx.tgt, cid, dict(m["mappings"]), ctx.folder_id)
        later = {x["id"] for x in comps[i + 1:]}
        deps = p["order"][:-1]
        wrong = [p["meta"][d].get("name") for d in deps if d in later]
        if wrong:
            raise PipelineError(f"order: '{ctx.meta[cid].get('name')}' depends on {wrong}, which are listed later. "
                                f"List dependencies first.")
        earlier = {x["id"] for x in comps[:i]}
        deps = [d for d in deps if d not in earlier]       # created by their own entry
        hit = p["root_existing_hit"] or {}
        issues = [f"connection '{n}' ({s}) has no mapping" for s, n in p["missing"].items()]
        issues += [f"'{n}' ({s}) has several matches in the target: {', '.join(ids)}"
                   for s, (n, ids) in p["ambiguous"].items()]
        if deps and not m["options"]["create_dependencies"]:
            issues.append(f"{len(deps)} dependencies would need creating and options.create_dependencies is false")
        row = {"id": cid, "name": ctx.meta[cid].get("name"), "type": ctx.meta[cid].get("type"),
               "action": "update" if p["root_existing"] else "create", "existing": p["root_existing"],
               "folder_move": bool(p["root_existing"] and ctx.folder_id and hit.get("folderId") != ctx.folder_id),
               "create_dependencies": [p["meta"][d].get("name") for d in deps],
               "reuse": [p["meta"][s].get("name") for s in p["reuse"]],
               "stale_mappings": [list(x) for x in p["stale"]], "issues": issues}
        rows.append(row)
        by_id[cid] = row
        blocked += [f"{row['name']}: {x}" for x in issues]

    apim_rows, notes = [], []
    if m["apim"]:
        problems, notes = validate_apim_ids(ctx.gql, m["apim"])
        if problems:
            raise PipelineError("API Management IDs:\n  - " + "\n  - ".join(problems))
    for e in m["apim"]:
        row = by_id[e["component"]]
        if row["type"] not in API_TYPES:
            raise PipelineError(f"apim: '{row['name']}' is a {row['type']}, not an API Service or API Proxy")
        cur = find_deployed_api(ctx.gql, ctx.env["id"], row["existing"]) if row["existing"] else None
        diff = apim_diff(cur, e)
        apim_rows.append({"component": e["component"], "name": row["name"], "deployed": bool(cur),
                          "changes": describe_diff(diff)})
    return {"mode": "plan", "release": m["release"], "environment": ctx.env["name"], "folder": ctx.folder_path,
            "components": rows, "apim": apim_rows, "blocked": blocked, "notes": notes}


def print_plan(plan):
    log(f"RELEASE {plan['release']}  ->  environment {plan['environment']}  folder {plan['folder'] or '(root)'}")
    for i, r in enumerate(plan["components"], 1):
        where = f"update {r['existing']}" if r["existing"] else "create"
        move = "  [will move to the target folder]" if r["folder_move"] else ""
        log(f"[{i}] {r['name']}  ({r['type']})  {r['id']}\n      {where}{move}")
        if r["create_dependencies"]:
            log(f"      create dependencies: {', '.join(r['create_dependencies'])}")
        if r["reuse"]:
            log(f"      reuse from target:   {', '.join(r['reuse'])}")
        for s, t, st in r["stale_mappings"]:
            log(f"      stale mapping ignored: {s} -> {t} [{st}]")
        for x in r["issues"]:
            log(f"      BLOCKED: {x}")
    for a in plan["apim"]:
        log(f"API MANAGEMENT {a['name']}" + ("" if a["deployed"] else "  (not deployed yet)"))
        for ch in a["changes"]:
            log(f"      {ch}")
    for n in plan["notes"]:
        log(f"NOTE: {n}")


# ------------------------------------------------------------------------------ apply
def build_notes(release):
    sha = os.environ.get("BUILD_SOURCEVERSION") or os.environ.get("GITHUB_SHA") or os.environ.get("CI_COMMIT_SHA") or ""
    run = os.environ.get("BUILD_BUILDNUMBER") or os.environ.get("GITHUB_RUN_ID") or os.environ.get("CI_PIPELINE_ID") or ""
    return " | ".join([release] + ([f"commit {sha[:10]}"] if sha else []) + ([f"run {run}"] if run else []))


def apply_component(ctx, cid, mappings):
    """Create or update one listed component (plus any missing dependencies). Returns a result row."""
    p = guard(migrate.plan, ctx.src, ctx.tgt, cid, mappings, ctx.folder_id)
    name = ctx.meta[cid].get("name")
    issues = [f"connection '{n}' ({s}) has no mapping" for s, n in p["missing"].items()]
    issues += [f"'{n}' ({s}) has several matches in the target: {', '.join(ids)}" for s, (n, ids) in p["ambiguous"].items()]
    deps = p["order"][:-1]
    if deps and not ctx.m["options"]["create_dependencies"]:
        issues.append("dependencies would need creating and options.create_dependencies is false")
    if issues:
        raise Blocked(f"{name}: " + "; ".join(issues))
    mappings.update(p["reuse"])
    existing, hit = p["root_existing"], p["root_existing_hit"] or {}
    desired = ctx.folder_id or hit.get("folderId")
    result = {"id": cid, "name": name, "type": ctx.meta[cid].get("type"), "dependencies_created": [], "action": None}
    for dcid in p["order"]:
        is_root = dcid == cid
        updating = is_root and existing
        stamp = migrate.make_stamp(ctx.src.account, dcid, p["xml"][dcid])
        new_xml, _, warns, _ = migrate.transform(p["xml"][dcid], mappings, desired if updating else ctx.folder_id,
                                                 hit.get("name") if updating else None,   # keep the copy's own name
                                                 existing if updating else None, stamp)
        for w in warns:
            log(f"    WARNING {p['meta'].get(dcid, {}).get('name')}: {w}")
        if updating:
            try:
                new_id, version = ctx.tgt.update(existing, new_xml)
                action = "updated"
            except migrate.UpdateError as exc:
                if "material" not in str(exc).lower():
                    raise PipelineError(f"{name}: update rejected: {exc}") from None
                new_id, version, action = existing, None, "unchanged"
            guard(migrate.ensure_folder, ctx.tgt, existing, desired, ctx.folder_path)
        else:
            new_id, version = guard(ctx.tgt.create, new_xml)
            note = migrate.renamed_note(ctx.tgt, new_xml)
            if note:                      # a number on a name is never acceptable: stop, and say how to fix it
                raise PipelineError(note + " Rename it in Boomi (or remove whatever holds that name), then run again: "
                                    "the copy is found by its source marker, so nothing is duplicated.")
            action = "created"
        mappings[dcid] = new_id
        if is_root:
            result.update(action=action, target_id=new_id, version=version)
        else:
            result["dependencies_created"].append({"name": p["meta"][dcid].get("name"), "target_id": new_id})
    return result


def apply_apim(ctx, e, target_id, keys):
    gql = ctx.gql
    cur = find_deployed_api(gql, ctx.env["id"], target_id)
    created = False
    if cur is None:
        if not e["create_if_missing"]:
            raise PipelineError("the API is not deployed in a gateway-attached environment, so plans cannot be attached. "
                                "Deploy it first, or set create_if_missing: true on this apim entry")
        d = {"apiComponentId": target_id, "environmentId": ctx.env["id"]}
        if e["plans"]:
            d["planIds"] = e["plans"]
        if e.get("keyless_plan"):
            d["keylessPlanId"] = e["keyless_plan"]
        if e.get("auth_source"):
            d["authSourceId"] = e["auth_source"]
        if e["required_roles"]:
            d["requiredRoles"] = e["required_roles"]
        gql.run(M_CREATE, {"d": d})
        created = True
        cur = find_deployed_api(gql, ctx.env["id"], target_id)
        if cur is None:
            raise PipelineError("the API was created through API Management but cannot be read back")
    diff = apim_diff(cur, e)
    row = {"component": e["component"], "deployed_api": cur["id"], "created": created,
           "updated": sorted(diff["input"]), "subscriptions_created": [], "subscriptions_updated": []}
    if diff["input"]:
        gql.run(M_UPDATE, {"d": {"id": cur["id"], **diff["input"]}})
    for s in diff["sub_create"]:
        res = gql.run(M_SUB_CREATE, {"s": {"deployedApiId": cur["id"], "applicationId": s["application"],
                                           "planId": s["plan"]}})["deployedApiSubscriptionCreate"]
        keys[f"{s['application']}@{cur['id']}"] = res["apiKeyId"]
        row["subscriptions_created"].append({"application": s["application"], "plan": s["plan"],
                                             "status": res["status"], "key": mask(res["apiKeyId"])})
    for key_id, s in diff["sub_update"]:
        res = gql.run(M_SUB_UPDATE, {"s": {"apiKeyId": key_id, "planId": s["plan"]}})["deployedApiSubscriptionUpdate"]
        row["subscriptions_updated"].append({"application": s["application"], "plan": s["plan"], "status": res["status"],
                                             "key": mask(key_id)})
    return row


def apply_release(ctx, phases, keys):
    m = ctx.m
    report = {"mode": "apply", "release": m["release"], "environment": ctx.env["name"], "components": [],
              "deployments": [], "apim": []}
    mappings, results = dict(m["mappings"]), {}
    for c in m["components"]:
        cid = c["id"]
        if "migrate" in phases:
            log(f"MIGRATE  {ctx.meta[cid].get('name')}")
            res = apply_component(ctx, cid, mappings)
            for d in res["dependencies_created"]:
                log(f"    created dependency {d['name']} -> {d['target_id']}")
            log(f"    {res['action']} -> {res['target_id']}")
        else:
            kind, val, _ = migrate.lookup_target(ctx.tgt, ctx.meta[cid], ctx.folder_id, marker=f"Source: {ctx.src.account}/{cid}")
            if kind != "one":
                raise PipelineError(f"{ctx.meta[cid].get('name')}: expected exactly one match in the target, found {kind}")
            mappings[cid] = val
            res = {"id": cid, "name": ctx.meta[cid].get("name"), "type": ctx.meta[cid].get("type"),
                   "action": "skipped", "target_id": val}
        results[cid] = res
        report["components"].append(res)

    if "deploy" in phases:
        notes = build_notes(m["release"])
        for c in m["components"]:
            res, mode = results[c["id"]], c["deploy"]
            if res["type"] not in deploy.PACKAGEABLE:
                log(f"DEPLOY   skip {res['name']}: a {res['type']} is packaged inside the process that uses it")
                continue
            if mode == "never" or (mode == "changed" and res["action"] not in ("created", "updated")):
                log(f"DEPLOY   skip {res['name']}: {res['action']}, deploy mode '{mode}'")
                continue
            pkg = guard(ctx.dep.package, res["target_id"], None, notes)
            dep = guard(ctx.dep.deploy, ctx.env["id"], pkg["packageId"], notes, m["options"]["deploy_paused"])
            log(f"DEPLOY   {res['name']}: package {pkg['packageId']} -> deployment {dep.get('deploymentId')} ({ctx.env['name']})")
            report["deployments"].append({"id": c["id"], "name": res["name"], "package_id": pkg["packageId"],
                                          "deployment_id": dep.get("deploymentId")})

    if "apim" in phases:
        for e in m["apim"]:
            res = results[e["component"]]
            if res["type"] not in API_TYPES:
                raise PipelineError(f"apim: '{res['name']}' is a {res['type']}, not an API Service or API Proxy")
            log(f"APIM     {res['name']}")
            row = apply_apim(ctx, e, res["target_id"], keys)
            for k in ("updated", "subscriptions_created", "subscriptions_updated"):
                if row[k]:
                    log(f"    {k.replace('_', ' ')}: {row[k]}")
            if not (row["created"] or row["updated"] or row["subscriptions_created"] or row["subscriptions_updated"]):
                log("    no change")
            report["apim"].append(row)
    report["mappings"] = {k: v for k, v in mappings.items()}
    return report


def write_json(path, data, private=False):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if private else 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    if private:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("manifest")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--plan", action="store_true", help="read-only: show what would happen")
    g.add_argument("--apply", action="store_true", help="make the changes")
    ap.add_argument("--phases", default=",".join(PHASES), help="comma list of: migrate, deploy, apim (default: all)")
    ap.add_argument("--report", help="write a JSON report (no secrets)")
    ap.add_argument("--write-keys", help="write newly created subscription API keys to this file (mode 600)")
    args = ap.parse_args(argv)
    phases = {p.strip() for p in args.phases.split(",") if p.strip()}
    report, keys, code = {}, {}, 0
    try:
        if not phases or phases - set(PHASES):
            raise PipelineError(f"--phases must be a comma list of {', '.join(PHASES)}")
        m = load_manifest(args.manifest)
        ctx = prepare(m, make_clients(m))
        if args.plan:
            report = plan_release(ctx)
            print_plan(report)
            if report["blocked"]:
                log(f"\n{len(report['blocked'])} item(s) need a decision before --apply will work.")
                code = 2
        else:
            report = apply_release(ctx, phases, keys)
            log("\nDone.")
    except Blocked as exc:
        log(f"\nBLOCKED: {exc}")
        report, code = {"error": str(exc), "blocked": True}, 2
    except PipelineError as exc:
        log(f"\nERROR: {exc}")
        report, code = {"error": str(exc)}, 1
    finally:
        if args.report:
            write_json(args.report, report)
        if args.write_keys and keys:
            write_json(args.write_keys, keys, private=True)
            log(f"{len(keys)} new API key(s) written to {args.write_keys} (mode 600). They are never printed.")
    return code


if __name__ == "__main__":
    sys.exit(main())
