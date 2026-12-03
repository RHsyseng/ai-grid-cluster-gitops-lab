#!/usr/bin/env python3
"""Render the Keycloak overlays and check the identity contract."""

import importlib.util
import json
import os
import subprocess
import sys

import yaml


APP = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
ROOT = os.path.normpath(os.path.join(APP, "../.."))
OVERLAYS = ("core", "default", "direct")
PREFERRED_USERNAME_MAPPER = "AI Grid preferred username"


def render(overlay):
    output = subprocess.check_output(["kubectl", "kustomize", os.path.join(APP, "overlays", overlay)])
    return [document for document in yaml.safe_load_all(output) if document]


def realm_import(documents):
    found = [
        document
        for document in documents
        if document.get("kind") == "ConfigMap"
        and document["metadata"]["name"].startswith("keycloak-realm-import-")
    ]
    assert len(found) == 1, found
    return json.loads(found[0]["data"]["saas-realm.json"])


def check_flow(realm):
    assert "authenticationFlows" not in realm


def check_realm_sync_jobs(documents, overlay):
    names = {"keycloak-realm-sync-bootstrap", "keycloak-saas-realm-sync"}
    jobs = [document for document in documents
            if document.get("kind") == "Job" and document["metadata"]["name"] in names]
    if overlay == "direct":
        assert not jobs, jobs
        return
    assert {job["metadata"]["name"] for job in jobs} == names, jobs
    assert all(
        job["metadata"]["labels"]["app.kubernetes.io/name"] == job["metadata"]["name"]
        for job in jobs
    )


def check_client_scopes(realm):
    assert realm.get("clientScopes") is None, realm.get("clientScopes")
    client = next(
        client
        for client in realm["clients"]
        if client["clientId"] == "${KEYCLOAK_CLIENT_ID}"
    )
    assert {"profile", "email"} <= set(client["defaultClientScopes"])
    preferred = [
        mapper
        for mapper in client["protocolMappers"]
        if mapper["name"] == PREFERRED_USERNAME_MAPPER
    ]
    assert not preferred, preferred


def check_user_profile(realm):
    providers = realm["components"]["org.keycloak.userprofile.UserProfileProvider"]
    assert len(providers) == 1, providers
    config = json.loads(providers[0]["config"]["kc.user.profile.config"][0])
    attributes = {attribute["name"]: attribute for attribute in config["attributes"]}
    assert {"username", "email", "firstName", "lastName"} <= attributes.keys(), attributes
    username = attributes["username"]
    assert username["displayName"] == "${username}", username
    assert username["required"] == {}, username
    assert username["permissions"] == {"view": ["admin"], "edit": ["admin"]}, username
    assert username["validations"] == {
        "length": {"min": 3, "max": 255},
        "username-prohibited-characters": {},
        "up-username-not-idn-homograph": {},
    }, username
    for name in ("email", "firstName", "lastName"):
        attribute = attributes[name]
        assert attribute["required"] == {"roles": ["user"]}, attribute
        assert attribute["permissions"] == {
            "view": ["admin", "user"], "edit": ["admin", "user"]
        }, attribute
        assert attribute["validations"]["length"] == {"max": 255}, attribute
        validator = "email" if name == "email" else "person-name-prohibited-characters"
        assert attribute["validations"][validator] == {}, attribute
        assert attribute["displayName"] == "${%s}" % name, attribute
    assert config["groups"] == [{
        "name": "user-metadata",
        "displayHeader": "User metadata",
        "displayDescription": "Attributes, which refer to user metadata",
    }], config
    assert config["unmanagedAttributePolicy"] == "ADMIN_EDIT"


def check_profile_username_mapper_sync():
    """Realm sync makes the profile scope's username mapper read the attribute."""
    path = os.path.join(APP, "base/manifests/scripts/sync-saas-realm.py")
    spec = importlib.util.spec_from_file_location("sync_saas_realm", path)
    sync = importlib.util.module_from_spec(spec)
    # No __pycache__ next to the script, which is shipped in a ConfigMap.
    sys.dont_write_bytecode = True
    spec.loader.exec_module(sync)

    class Admin:
        def __init__(self, mapper):
            self.mapper = mapper
            self.puts = []

        def call(self, method, path, body=None):
            if method == "GET" and path == "/client-scopes":
                return [{"id": "profile-id", "name": "profile"}]
            if method == "GET":
                return [self.mapper]
            self.puts.append((path, body))

    built_in = {"id": "m1", "name": "username", "protocolMapper": "oidc-usermodel-property-mapper",
                "config": {"claim.name": "preferred_username", "user.attribute": "username"}}
    # Pointed at the attribute but still the property mapper, as a realm synced
    # before this check has it.
    half_done = dict(built_in, config=dict(built_in["config"], **{"user.attribute": "maas_preferred_username"}))
    for current in (built_in, half_done):
        admin = Admin(current)
        sync.update_profile_username_mapper(admin)
        assert len(admin.puts) == 1, admin.puts
        written = admin.puts[0][1]
        assert written["protocolMapper"] == "oidc-usermodel-attribute-mapper", written
        assert written["config"]["user.attribute"] == "maas_preferred_username", written
        assert written["config"]["claim.name"] == "preferred_username", written
        # The next sync finds it in place and writes nothing.
        admin = Admin(written)
        sync.update_profile_username_mapper(admin)
        assert admin.puts == [], admin.puts


def main():
    check_profile_username_mapper_sync()
    realms = {}
    for overlay in OVERLAYS:
        documents = render(overlay)
        check_realm_sync_jobs(documents, overlay)
        realms[overlay] = realm_import(documents)
        check_flow(realms[overlay])
        check_client_scopes(realms[overlay])
        check_user_profile(realms[overlay])
        assert realms[overlay].get("identityProviders", []) == []
        assert realms[overlay].get("identityProviderMappers", []) == []
    print("identity contract render checks: ok")


if __name__ == "__main__":
    main()
