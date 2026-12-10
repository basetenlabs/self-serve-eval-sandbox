"""The hosted page's own sandbox on Blaxel, behind the same interface as eval_sandbox/baseten.py's Client.

Only the page's sandbox lives here: its runs' trial sandboxes stay on Baseten Sandboxes, created with the
Baseten key the page gets. Baseten Sandboxes run on Blaxel, so everything inside a sandbox (`/process`,
`/filesystem`) is the same API on both and is inherited unchanged; what differs is the management API that
creates the sandbox, its volume, previews, image and application.

    Management API  https://api.blaxel.ai/v0/...  with BL_API_KEY (a workspace service account) and the
                    workspace in X-Blaxel-Workspace
    Image           built from hosted/Dockerfile with `bl push`, which packages, uploads and follows the build
    Application     binds a fixed custom domain to the sandbox (ai.blaxel.experimental/bind-to-sandbox), so the
                    page keeps its address whatever happens to the sandbox

Standard library only, like the rest of the deploy: CI runs it on the runner's Python.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from eval_sandbox.baseten import Client as SandboxClient, SandboxError  # noqa: E402

API = "https://api.blaxel.ai/v0"
BIND = "ai.blaxel.experimental/bind-to-sandbox"
# Baseten names a lifecycle policy TTL_IDLE, Blaxel ttl-idle.
POLICY = {"TTL_IDLE": "ttl-idle", "TTL_MAX_AGE": "ttl-max-age", "DATE": "date"}
READY = ("DEPLOYED", "STANDBY")  # a sandbox on standby wakes on its next call


def quote(name: str) -> str:
    return urllib.parse.quote(name, safe="")


def megabytes(size: str) -> int:
    """'30Gi' -> 30720: Blaxel sizes volumes in megabytes."""
    units = {"Mi": 1, "Gi": 1024, "Ti": 1024 * 1024}
    for unit, factor in units.items():
        if size.endswith(unit):
            return int(size[: -len(unit)]) * factor
    return int(size)


def sandbox_record(found: dict) -> dict:
    """A Blaxel sandbox as the deploy reads a Baseten one: name, status, url, created_at."""
    meta = found.get("metadata") or {}
    return {"name": meta.get("name"), "status": found.get("status"), "url": meta.get("url") or "",
            "created_at": meta.get("createdAt") or "", "labels": meta.get("labels") or {}}


def sandbox_body(body: dict) -> dict:
    """The deploy's sandbox request (Baseten's shape) as Blaxel's. Blaxel deletes a sandbox only on a policy
    or ttl it is given; ttl-idle there counts only standby changes as activity, so a page that runs for weeks
    would be deleted by it: idle policies are dropped, and a ttl (the deploy's --ttl, for previews) kept."""
    runtime = {"image": body["image"], "memory": body["memory"],
               "ports": [{"name": p["name"], "target": p["target"], "protocol": p.get("protocol", "HTTP")}
                         for p in body.get("ports") or []]}
    if body.get("ttl"):
        runtime["ttl"] = body["ttl"]
    spec = {"region": body["region"], "runtime": runtime,
            "volumes": [{"name": v["name"], "mountPath": v["mount_path"], "readOnly": v.get("read_only", False)}
                        for v in body.get("volumes") or []]}
    policies = [{"type": POLICY[p["type"]], "value": p["value"], "action": p.get("action", "DELETE").lower()}
                for p in ((body.get("lifecycle") or {}).get("expiration_policies") or [])
                if p["type"] != "TTL_IDLE"]
    if policies:
        spec["lifecycle"] = {"expirationPolicies": policies}
    return {"metadata": {"name": body["name"], "labels": body.get("labels") or {}}, "spec": spec}


class Client(SandboxClient):
    """The page's sandbox in one Blaxel workspace. `max_age_days` is None: nothing deletes it on a timer, so
    the deploy never needs to renew it."""
    max_age_days = None

    def __init__(self, api_key: str, workspace: str, api: str = API):
        if not api_key or not workspace:
            raise SandboxError("BL_API_KEY and BL_WORKSPACE are required to host the page on Blaxel.")
        super().__init__(api_key, None, api)
        self.workspace = workspace

    def _send(self, url: str, method: str = "GET", *, headers: dict | None = None, **kwargs):
        return super()._send(url, method, headers={"X-Blaxel-Workspace": self.workspace, **(headers or {})}, **kwargs)

    def token(self) -> str:
        return self.key  # a service account key is accepted as is, by the API and by a sandbox's own URL

    # --- Sandboxes ------------------------------------------------------------------------------------
    def get(self, name: str) -> dict | None:
        found = self.manage("GET", f"/sandboxes/{quote(name)}", allow=(404,))
        return None if found.get("status") == 404 else sandbox_record(found)

    def create(self, body: dict, timeout: int = 300) -> dict:
        return self.wait(sandbox_record(self.manage("POST", "/sandboxes", sandbox_body(body))), timeout)

    def wait(self, box: dict, timeout: int = 300) -> dict:
        deadline = time.time() + timeout
        while box.get("status") not in READY or not box.get("url"):
            if box.get("status") in ("FAILED", "TERMINATED"):
                raise SandboxError(f"Sandbox {box.get('name')} is {box.get('status')}")
            if time.time() > deadline:
                raise SandboxError(f"Sandbox {box.get('name')} is still {box.get('status')} after {timeout}s")
            time.sleep(2)
            box = self.get(box["name"]) or {"name": box["name"], "status": "DEPLOYING"}
        return box

    def delete(self, name: str) -> None:
        self.manage("DELETE", f"/sandboxes/{quote(name)}", allow=(404,))

    def preview(self, sandbox: str, name: str, port: int, public: bool = True) -> str:
        path = f"/sandboxes/{quote(sandbox)}/previews"
        found = self.manage("GET", f"{path}/{quote(name)}", allow=(404,))
        if found.get("status") == 404:
            found = self.manage("POST", path, {"metadata": {"name": name}, "spec": {"port": port, "public": public}})
        url = (found.get("spec") or {}).get("url")
        if not url:
            raise SandboxError(f"Preview {name} of {sandbox} has no URL: {json.dumps(found)[:300]}")
        return url.rstrip("/")

    # --- Volumes --------------------------------------------------------------------------------------
    def volume(self, name: str, size: str, region: str, timeout: int = 300) -> dict:
        path = f"/volumes/{quote(name)}"
        found = self.manage("GET", path, allow=(404,))
        if found.get("status") == 404:
            found = self.manage("POST", "/volumes", {"metadata": {"name": name},
                                                     "spec": {"size": megabytes(size), "region": region}})
        deadline = time.time() + timeout
        while found.get("status") in ("DEPLOYING", "UPLOADING", "BUILDING"):
            if time.time() > deadline:
                raise SandboxError(f"Volume {name} is still {found.get('status')} after {timeout}s")
            time.sleep(2)
            found = self.manage("GET", path)
        return found

    def volume_attached(self, name: str) -> str | None:
        """What the volume is attached to ("sandbox:<name>"), or None."""
        return (self.manage("GET", f"/volumes/{quote(name)}", allow=(404,)).get("state") or {}).get("attachedTo")

    def delete_volume(self, name: str) -> None:
        self.manage("DELETE", f"/volumes/{quote(name)}", allow=(404,))

    # --- Image ----------------------------------------------------------------------------------------
    def image_ref(self, name: str) -> str | None:
        """The image's reference for a sandbox once it has a built tag, else None."""
        found = self.manage("GET", f"/images/sandbox/{quote(name)}", allow=(404,))
        if found.get("status") == 404:
            return None
        tags = [t.get("name") for t in ((found.get("spec") or {}).get("tags") or []) if t.get("name")]
        return f"{self.workspace}/sandbox/{name}:{'latest' if 'latest' in tags else tags[0]}" if tags else None

    def build_image(self, name: str, files: dict[str, bytes], memory: int = 4096, timeout: int = 1800) -> str:
        """Builds the image with `bl push` (packaging, upload and the build's logs) and returns its reference."""
        if not shutil.which("bl"):
            raise SandboxError("the Blaxel CLI `bl` builds the page's image: "
                               "curl -fsSL https://raw.githubusercontent.com/blaxel-ai/toolkit/main/install.sh | sh")
        with tempfile.TemporaryDirectory() as folder:
            for path, content in files.items():
                (Path(folder) / path).write_bytes(content)
            (Path(folder) / "blaxel.toml").write_text(f'name = "{name}"\ntype = "sandbox"\n\n[runtime]\nmemory = {memory}\n')
            env = {**os.environ, "BL_API_KEY": self.key, "BL_WORKSPACE": self.workspace}
            # From inside the folder: bl looks for the Dockerfile and blaxel.toml where it runs, whatever -d says.
            done = subprocess.run(["bl", "--skip-version-warning", "push", "-d", ".", "--name", name, "--type", "sandbox",
                                   "-w", self.workspace, "--yes"], cwd=folder, env=env, timeout=timeout)
            if done.returncode:
                raise SandboxError(f"bl push of image {name} failed ({done.returncode}); its build log is above")
        ref = self.image_ref(name)
        if not ref:
            raise SandboxError(f"bl push finished but image {name} has no tag yet")
        return ref

    # --- Application and its domain -------------------------------------------------------------------
    def application(self, name: str, sandbox: str, port: int, region: str, domains: list[str] | None = None) -> dict:
        """The application `name` bound to `sandbox` on `port`, created or updated; with `domains`, serving them."""
        spec = {"enabled": True, "region": region, "port": port, "extensions": {BIND: {"sandbox": sandbox}}}
        if domains:
            spec["urls"] = [{"domain": d} for d in domains]
        body = {"metadata": {"name": name}, "spec": spec}
        if self.manage("GET", f"/applications/{quote(name)}", allow=(404,)).get("status") == 404:
            return self.manage("POST", "/applications", body)
        return self.manage("PUT", f"/applications/{quote(name)}", body)

    def app_domain(self, app: str, domain: str, region: str) -> dict:
        """The custom domain `domain` registered on application `app` (registered when missing), then verified
        when its DNS records are in place. Its spec carries `status` and the `cnameRecords` DNS needs."""
        found = self.manage("GET", f"/customdomains/{quote(domain)}", allow=(404,))
        if found.get("status") == 404:
            found = self.manage("POST", f"/applications/{quote(app)}/customdomains",
                                {"metadata": {"name": domain}, "spec": {"region": region}})
        if (found.get("spec") or {}).get("status") != "verified":
            checked = self.manage("POST", f"/customdomains/{quote(domain)}/verify", allow=(400, 404, 409, 422))
            if (checked.get("spec") or {}).get("status"):
                found = checked
        return found
