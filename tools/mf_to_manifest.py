#!/usr/bin/env python3
"""
Turn a release definition (key=value lines, like InterfaceDefs/*.mf.Prod) into a pipeline manifest (YAML).

  python3 tools/mf_to_manifest.py InterfaceDefs/customer-mock.mf.Prod > manifest.yml

Keys (lists are comma separated; lines starting with # are comments):

  release            label for logs and notes (default: the file name)
  sourceAccount      Boomi account the components are copied from            (required)
  targetAccount      Boomi account they are promoted into                    (required)
  folder             exact path of the target folder  | folderId
  boomiEnvironment   Boomi environment to deploy to (default: the file suffix, e.g. Prod) | boomiEnvironmentId

  subProcesses       sub-processes, listed first
  processRoute       the Process Route component(s)
  webService         the listener (web service) process(es)
  apiService         the API Service component (one)
        -> deployed in that order, so dependencies come first

  mappings           connections to reuse in the target:  sourceId:targetId,sourceId:targetId
  planIds            API Management plan ID(s) in the target gateway
  keylessPlan        one of the plans, offered without a key
  authSourceId       authentication source for the API
  requiredRoles      role ID(s) the API requires
  applicationId      application ID(s) to subscribe to the API
  subscriptionPlanId plan those applications use (default: the first plan)
  exclusivePlans     true = the API ends up with exactly these plans (default false: add only)
  createApiIfMissing true = deploy the API through API Management if it is not deployed yet

  deploy             changed (default) | always | never   (for every listed component)
  listenerStatus     PAUSED = deploy listener processes paused
  createDependencies true (default) | false
"""
import os
import re
import sys

import yaml

UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
ALIASES = {"subProcess": "subProcesses", "planId": "planIds", "applicationIds": "applicationId", "roles": "requiredRoles"}
KNOWN = {"release", "sourceAccount", "targetAccount", "folder", "folderId", "boomiEnvironment", "boomiEnvironmentId", "subProcesses",
         "processRoute", "webService", "apiService", "mappings", "planIds", "keylessPlan", "authSourceId", "requiredRoles",
         "applicationId", "subscriptionPlanId", "exclusivePlans", "createApiIfMissing", "deploy", "listenerStatus", "createDependencies"}


def parse(path):
    props, errs = {}, []
    with open(path, encoding="utf-8") as fh:
        for n, raw in enumerate(fh, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                errs.append(f"line {n}: expected key=value")
                continue
            k, v = line.split("=", 1)
            k = ALIASES.get(k.strip(), k.strip())
            if k not in KNOWN:
                errs.append(f"line {n}: unknown key '{k}'")
            props[k] = v.strip()
    return props, errs


def items(props, key):
    return [x.strip() for x in props.get(key, "").split(",") if x.strip()]


def flag(props, key, default=False):
    v = props.get(key)
    return default if v is None or v == "" else v.strip().lower() in ("true", "yes", "1")


def convert(props, path):
    errs = []

    def uuids(key, values):
        for v in values:
            if not UUID.match(v):
                errs.append(f"{key}: '{v}' is not a lowercase UUID")
        return values

    for key in ("sourceAccount", "targetAccount"):
        if not props.get(key):
            errs.append(f"{key} is required")
    comps = []
    for key in ("subProcesses", "processRoute", "webService", "apiService"):
        comps += uuids(key, items(props, key))
    api = items(props, "apiService")
    if len(api) > 1:
        errs.append("apiService: give one API Service")
    if not comps:
        errs.append("list at least one component (subProcesses, processRoute, webService, apiService)")

    suffix = os.path.basename(path).rsplit(".", 1)[-1]
    target = {"account": props.get("targetAccount", "")}
    if props.get("folderId"):
        target["folder_id"] = props["folderId"]
    elif props.get("folder"):
        target["folder"] = props["folder"]
    if props.get("boomiEnvironmentId"):
        target["environment_id"] = props["boomiEnvironmentId"]
    else:
        target["environment"] = props.get("boomiEnvironment") or suffix

    mappings = {}
    for pair in items(props, "mappings"):
        if ":" not in pair:
            errs.append(f"mappings: '{pair}' should be sourceId:targetId")
            continue
        s, t = pair.split(":", 1)
        mappings[s.strip()] = t.strip()
        uuids("mappings", [s.strip(), t.strip()])

    mode = props.get("deploy", "changed")
    manifest = {"release": props.get("release") or os.path.basename(path), "source": {"account": props.get("sourceAccount", "")},
                "target": target, "components": [({"id": c} if mode == "changed" else {"id": c, "deploy": mode}) for c in comps]}
    if mappings:
        manifest["mappings"] = mappings

    plans, apps = uuids("planIds", items(props, "planIds")), uuids("applicationId", items(props, "applicationId"))
    keyless, auth = props.get("keylessPlan", ""), props.get("authSourceId", "")
    roles = uuids("requiredRoles", items(props, "requiredRoles"))
    sub_plan = props.get("subscriptionPlanId") or (plans[0] if plans else "")
    for key, v in (("keylessPlan", keyless), ("authSourceId", auth), ("subscriptionPlanId", sub_plan)):
        if v:
            uuids(key, [v])
    if apps and not sub_plan:
        errs.append("applicationId needs planIds or subscriptionPlanId")
    if api and (plans or auth or apps or roles or keyless):
        for p in (keyless, sub_plan):
            if p and p not in plans:
                plans.append(p)      # the plan must be attached to the API before anything subscribes to it
        entry = {"component": api[0], "plans": plans}
        if keyless:
            entry["keyless_plan"] = keyless
        if auth:
            entry["auth_source"] = auth
        if roles:
            entry["required_roles"] = roles
        if flag(props, "exclusivePlans"):
            entry["exclusive"] = True
        if flag(props, "createApiIfMissing"):
            entry["create_if_missing"] = True
        if apps:
            entry["subscriptions"] = [{"application": a, "plan": sub_plan} for a in apps]
        manifest["apim"] = [entry]
    elif not api and (plans or auth or apps):
        errs.append("plans, an authentication source or applications need an apiService")

    options = {}
    if not flag(props, "createDependencies", True):
        options["create_dependencies"] = False
    if props.get("listenerStatus", "").upper() == "PAUSED":
        options["deploy_paused"] = True
    if options:
        manifest["options"] = options
    return manifest, errs


def main(argv):
    if len(argv) != 2:
        sys.exit(__doc__)
    props, errs = parse(argv[1])
    manifest, more = convert(props, argv[1])
    errs += more
    if errs:
        sys.exit(f"{argv[1]}:\n  - " + "\n  - ".join(errs))
    yaml.safe_dump(manifest, sys.stdout, sort_keys=False, default_flow_style=False)


if __name__ == "__main__":
    main(sys.argv)
