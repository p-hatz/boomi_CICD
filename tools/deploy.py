#!/usr/bin/env python3
"""
Package one or more components and deploy each package to a named environment.

Usage:
  deploy.py <component-id> [<component-id> ...] --env "<environment name>" [options]

Each component gets its OWN packaged component, then its own deployment, in the order given.
Pass IDs in dependency order for flows that must be deployed independently
(for example: subprocesses, then the Process Route, then the parent process).

Options:
  --env NAME        Environment name in the account (exact match). Required.
  --version V       Package version for every component (default: the platform assigns one).
  --notes TEXT      Notes for the package and the deployment.
  --paused          Deploy listener processes in a PAUSED state (default: RUNNING).
  --dry-run         Resolve the environment and components, print the plan, change nothing.
  --skip-dependents Skip components that cannot be packaged on their own (operations, profiles,
                    scripts...) with a note, instead of stopping. They travel inside the process.

Environment variables (an API token belongs to one account):
  BOOMI_ACCOUNT, BOOMI_USER, BOOMI_TOKEN
    (falls back to BOOMI_TGT_ACCOUNT / BOOMI_TGT_USER / BOOMI_TGT_TOKEN from migrate.py)
  BOOMI_API_BASE    optional (GB: https://api.platform.gb.boomi.com)

Required privileges: API, PACKAGE_MANAGEMENT (package) and DEPLOY (deploy).
"""
import argparse
import datetime
import os
import sys

import requests

# Component types the platform lets you package and deploy on their own. Everything else
# (connections, operations, maps, profiles...) travels inside the process that uses it.
PACKAGEABLE = {"process", "webservice", "webservice.external", "processroute",
               "certificate", "customlibrary", "flowservice", "tpgroup"}


class Api:
    def __init__(self, base, account, user, token):
        self.base, self.account = base.rstrip("/"), account
        self.s = requests.Session()
        self.s.auth = (user if user.startswith("BOOMI_TOKEN.") else "BOOMI_TOKEN." + user, token)

    def _raw(self, method, path, **kw):
        url = f"{self.base}/api/rest/v1/{self.account}/{path}"
        return self.s.request(method, url, timeout=60, headers={"Accept": "application/json"}, **kw)

    def _json(self, method, path, **kw):
        r = self._raw(method, path, **kw)
        if not r.ok:
            sys.exit(f"{method} {path} failed: {r.status_code}\n{r.text}")
        return r.json()

    def environments(self, name=None):
        body = {"QueryFilter": {"expression": {"operator": "EQUALS", "property": "name",
                                               "argument": [name]}}} if name else {}
        data = self._json("POST", "Environment/query", json=body)
        out = []
        while True:
            result = data.get("result", [])
            out += [result] if isinstance(result, dict) else result
            if not data.get("queryToken"):
                return out
            data = self._json("POST", "Environment/queryMore", data=data["queryToken"],
                              headers={"Content-Type": "text/plain"})

    def get_meta(self, cid):
        r = self._raw("GET", f"ComponentMetadata/{cid}")
        if not r.ok:
            return None
        meta = r.json()
        return None if str(meta.get("deleted")).lower() == "true" else meta

    def package(self, cid, version, notes):
        body = {"componentId": cid, "notes": notes}
        if version:
            body["packageVersion"] = version
        return self._json("POST", "PackagedComponent", json=body)

    def deploy(self, env_id, package_id, notes, paused):
        body = {"environmentId": env_id, "packageId": package_id, "notes": notes}
        if paused:
            body["listenerStatus"] = "PAUSED"
        return self._json("POST", "DeployedPackage", json=body)


def first_env(*names):
    for n in names:
        if os.environ.get(n):
            return os.environ[n]
    sys.exit(f"Missing environment variable {' (or '.join(names)}{')' if len(names) > 1 else ''}")


def resolve_environment(api, name):
    hits = api.environments(name)
    if len(hits) == 1:
        return hits[0]
    if not hits:
        known = sorted(e.get("name", "?") for e in api.environments())
        sys.exit(f"No environment named '{name}'. Available: {', '.join(known) or '(none)'}")
    lines = [f"  {e.get('id')}  ({e.get('classification')})" for e in hits]
    sys.exit(f"{len(hits)} environments are named '{name}':\n" + "\n".join(lines))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("component_ids", nargs="+")
    ap.add_argument("--env", required=True, dest="env_name")
    ap.add_argument("--version")
    ap.add_argument("--notes")
    ap.add_argument("--paused", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--skip-dependents", action="store_true")
    args = ap.parse_args()

    api = Api(os.environ.get("BOOMI_API_BASE", "https://api.boomi.com"),
              first_env("BOOMI_ACCOUNT", "BOOMI_TGT_ACCOUNT"),
              first_env("BOOMI_USER", "BOOMI_TGT_USER"),
              first_env("BOOMI_TOKEN", "BOOMI_TGT_TOKEN"))

    env = resolve_environment(api, args.env_name)
    print(f"Environment: {env.get('name')} ({env.get('classification')})  {env.get('id')}")

    # Validate everything first so nothing is half-deployed because of a typo.
    plan = []
    for cid in args.component_ids:
        meta = api.get_meta(cid)
        if not meta:
            sys.exit(f"{cid} is not a live component in this account")
        if meta.get("type") not in PACKAGEABLE:
            if args.skip_dependents:
                print(f"  skipping {meta.get('type'):<20} {meta.get('name')}  ({cid}): packaged inside the process that uses it")
                continue
            sys.exit(f"'{meta.get('name')}' ({cid}) is a {meta.get('type')}: it cannot be packaged on its own. "
                     f"It is packaged with the process that uses it. (Use --skip-dependents to skip such components.)")
        plan.append((cid, meta))
        print(f"  will package + deploy: {meta.get('type'):<20} {meta.get('name')}  ({cid})")
    if not plan:
        sys.exit("Nothing to package: none of those components can be packaged on their own.")
    if args.dry_run:
        print("Dry run: nothing changed.")
        return

    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    notes = args.notes or f"Packaged and deployed by deploy.py, {stamp}"
    for cid, meta in plan:
        pkg = api.package(cid, args.version, notes)
        print(f"packaged  {meta.get('name')}: package {pkg.get('packageId')} (v{pkg.get('packageVersion')})")
        dep = api.deploy(env["id"], pkg["packageId"], notes, args.paused)
        print(f"deployed  {meta.get('name')}: deployment {dep.get('deploymentId')} "
              f"(v{dep.get('version')}, listener {dep.get('listenerStatus', 'n/a')}) -> {env.get('name')}")


if __name__ == "__main__":
    main()
