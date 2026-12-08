#!/usr/bin/env python3
import argparse
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from enum import Enum

USESEND_API = "https://usesend.horus.maix.ovh/api/v1"
USESEND_REGION = "eu-west-3"
USESEND_KEY_SECRET = ("/claude/usesend", "API_KEY")
CLOUDFLARE_API = "https://api.cloudflare.com/client/v4"
CLOUDFLARE_TOKEN_SECRET = ("/cloudflare/api-token", "API_TOKEN")
INFISICAL_API = "https://eu.infisical.com/api"
INFISICAL_CLIENT_ID = "4e81b5dd-3333-4638-a3f5-2596e6bee75e"
INFISICAL_CLIENT_SECRET_KEYCHAIN = "infisical-client-secret"
INFISICAL_PROJECT_ID = "d9444d7d-7787-4a83-898a-406224057ba8"
INFISICAL_ENVIRONMENT = "prod"
VERIFY_TIMEOUT_SECONDS = 3600
VERIFY_POLL_SECONDS = 30


class Verification(Enum):
    VERIFIED = "verified"
    FAILED = "verification FAILED: compare the DNS records with the domain page in useSend"
    TIMED_OUT = "still pending after 1 hour: check the domain page in useSend"


class ApiError(Exception):
    pass


class ConflictError(Exception):
    pass


def http_json(method, url, token=None, body=None):
    headers = {"User-Agent": "homelab-usesend-domain/1", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, method=method, headers=headers, data=data)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = response.read()
            return json.loads(payload) if payload else None
    except urllib.error.HTTPError as error:
        raise ApiError(f"{method} {url} -> {error.code}: {error.read().decode()[:300]}") from None


class Infisical:
    def __init__(self):
        client_secret = subprocess.run(
            ["security", "find-generic-password", "-s", INFISICAL_CLIENT_SECRET_KEYCHAIN, "-w"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        login = http_json("POST", f"{INFISICAL_API}/v1/auth/universal-auth/login",
                          body={"clientId": INFISICAL_CLIENT_ID, "clientSecret": client_secret})
        self._token = login["accessToken"]

    def secret(self, path, key):
        query = urllib.parse.urlencode({
            "workspaceId": INFISICAL_PROJECT_ID, "environment": INFISICAL_ENVIRONMENT, "secretPath": path,
        })
        return http_json("GET", f"{INFISICAL_API}/v3/secrets/raw/{key}?{query}", self._token)["secret"]["secretValue"]


@dataclass(frozen=True)
class DnsRecord:
    type: str
    name: str
    content: str
    priority: int | None = None

    def purpose(self):
        if self.type == "MX":
            return "mx"
        if "._domainkey." in f".{self.name}":
            return "dkim"
        tag = self.content.split(";", 1)[0].split(" ", 1)[0].strip().lower()
        return {"v=spf1": "spf", "v=dmarc1": "dmarc"}.get(tag, "other")

    def same_purpose(self, other):
        return self.type == other.type and self.name == other.name and self.purpose() == other.purpose()


def unquote(content):
    content = content.strip()
    if len(content) >= 2 and content[0] == content[-1] == '"':
        return "".join(re.findall(r'"((?:[^"\\]|\\.)*)"', content))
    return content


class UseSend:
    def __init__(self, api_key):
        self._key = api_key

    def find_domain(self, name):
        return next((d for d in http_json("GET", f"{USESEND_API}/domains", self._key) if d["name"] == name), None)

    def create_domain(self, name):
        return http_json("POST", f"{USESEND_API}/domains", self._key, {"name": name, "region": USESEND_REGION})

    def get_domain(self, domain_id):
        return http_json("GET", f"{USESEND_API}/domains/{domain_id}", self._key)

    def verify_domain(self, domain_id):
        http_json("PUT", f"{USESEND_API}/domains/{domain_id}/verify", self._key)

    def delete_domain(self, domain_id):
        http_json("DELETE", f"{USESEND_API}/domains/{domain_id}", self._key)


class Cloudflare:
    def __init__(self, token):
        self._token = token

    def zone_for(self, domain):
        labels = domain.split(".")
        for start in range(len(labels) - 1):
            candidate = ".".join(labels[start:])
            zones = http_json("GET", f"{CLOUDFLARE_API}/zones?name={candidate}", self._token)["result"]
            if zones:
                return zones[0]["id"], candidate
        raise ApiError(f"no Cloudflare zone found for {domain}")

    def records(self, zone_id, name):
        result = http_json("GET", f"{CLOUDFLARE_API}/zones/{zone_id}/dns_records?name={name}", self._token)["result"]
        return [(r["id"], DnsRecord(r["type"], r["name"], unquote(r["content"]), r.get("priority")))
                for r in result if r["type"] in ("MX", "TXT")]

    def create(self, zone_id, record):
        body = {"type": record.type, "name": record.name, "content": record.content, "ttl": 1, "proxied": False}
        if record.priority is not None:
            body["priority"] = record.priority
        http_json("POST", f"{CLOUDFLARE_API}/zones/{zone_id}/dns_records", self._token, body)

    def delete(self, zone_id, record_id):
        http_json("DELETE", f"{CLOUDFLARE_API}/zones/{zone_id}/dns_records/{record_id}", self._token)


def required_records(domain, zone_name):
    return [
        DnsRecord(r["type"], f"{r['name']}.{zone_name}",
                  r["value"], int(r["priority"]) if r.get("priority") else None)
        for r in domain["dnsRecords"]
    ]


@dataclass
class DnsPlan:
    to_create: list
    already_present: list


def plan_dns(required, existing_by_name):
    plan = DnsPlan([], [])
    for record in required:
        existing = [e for _, e in existing_by_name.get(record.name, []) if record.same_purpose(e)]
        if record in existing:
            plan.already_present.append(record)
        elif record.name.startswith("_dmarc.") and existing:
            plan.already_present.append(existing[0])
        elif existing:
            raise ConflictError(f"{record.name} already has a different {record.type} record: {existing[0].content}")
        else:
            plan.to_create.append(record)
    return plan


class DomainProvisioner:
    def __init__(self, usesend, cloudflare, log=print, sleep=time.sleep):
        self._usesend = usesend
        self._cloudflare = cloudflare
        self._log = log
        self._sleep = sleep

    def add(self, name):
        domain = self._usesend.find_domain(name) or self._usesend.create_domain(name)
        domain = self._usesend.get_domain(domain["id"])
        self._log(f"useSend domain {name} id={domain['id']} status={domain['status']}")
        zone_id, zone_name = self._cloudflare.zone_for(name)
        required = required_records(domain, zone_name)
        existing = {r.name: self._cloudflare.records(zone_id, r.name) for r in required}
        plan = plan_dns(required, existing)
        for record in plan.already_present:
            self._log(f"keep    {record.type:3} {record.name}")
        for record in plan.to_create:
            self._cloudflare.create(zone_id, record)
            self._log(f"created {record.type:3} {record.name}")
        return self._verify(domain["id"])

    def remove(self, name):
        domain = self._usesend.find_domain(name)
        if domain is None:
            self._log(f"useSend has no domain {name}; nothing removed")
            return
        domain = self._usesend.get_domain(domain["id"])
        zone_id, zone_name = self._cloudflare.zone_for(name)
        owned = [r for r in required_records(domain, zone_name) if r.purpose() != "dmarc"]
        for record_name in sorted({r.name for r in owned}):
            for record_id, record in self._cloudflare.records(zone_id, record_name):
                if record in owned:
                    self._cloudflare.delete(zone_id, record_id)
                    self._log(f"deleted {record.type:3} {record.name}")
        self._usesend.delete_domain(domain["id"])
        self._log(f"deleted useSend domain {name} id={domain['id']}")

    def _verify(self, domain_id):
        self._usesend.verify_domain(domain_id)
        deadline = time.monotonic() + VERIFY_TIMEOUT_SECONDS
        first_poll = True
        while True:
            domain = self._usesend.get_domain(domain_id)
            self._log(f"status={domain['status']} dkim={domain.get('dkimStatus')} spf={domain.get('spfDetails')}")
            if domain["status"] == "SUCCESS":
                return Verification.VERIFIED
            if domain["status"] == "FAILED" and not first_poll:
                return Verification.FAILED
            if time.monotonic() >= deadline:
                return Verification.TIMED_OUT
            first_poll = False
            self._sleep(VERIFY_POLL_SECONDS)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Register a sending domain in useSend and publish its DNS in Cloudflare.")
    parser.add_argument("action", choices=["add", "remove"])
    parser.add_argument("domain")
    args = parser.parse_args(argv)
    try:
        infisical = Infisical()
        provisioner = DomainProvisioner(
            UseSend(infisical.secret(*USESEND_KEY_SECRET)),
            Cloudflare(infisical.secret(*CLOUDFLARE_TOKEN_SECRET)),
        )
        if args.action == "add":
            result = provisioner.add(args.domain)
            print(result.value)
            return 0 if result is Verification.VERIFIED else 2
        provisioner.remove(args.domain)
        return 0
    except subprocess.CalledProcessError:
        print(f"error: could not read {INFISICAL_CLIENT_SECRET_KEYCHAIN} from the macOS keychain", file=sys.stderr)
        return 1
    except (ApiError, ConflictError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
