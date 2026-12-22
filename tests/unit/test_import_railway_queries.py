"""Every field, argument and variable type in our queries exists in the recorded introspection."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from ownyard.importers import railway_api as api
from railway_fakes import FIXTURES

SCHEMA: dict[str, Any] = json.loads((FIXTURES / "introspection.json").read_text(encoding="utf-8"))
TYPES: dict[str, Any] = SCHEMA["types"]
TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[{}()$:!,\[\]]|\"[^\"]*\"|[0-9]+")

QUERIES = {
    "Q_PROJECT_TOKEN": api.Q_PROJECT_TOKEN,
    "Q_PROJECT": api.Q_PROJECT,
    "Q_INSTANCES": api.Q_INSTANCES,
    "Q_VOLUMES": api.Q_VOLUMES,
    "Q_CONFIG": api.Q_CONFIG,
    "Q_VARIABLES": api.Q_VARIABLES,
}


def base_type(ref: str) -> str:
    return ref.strip("![]")


class Walker:
    def __init__(self, query: str) -> None:
        self.tokens = TOKEN_RE.findall(query)
        self.pos = 0
        self.declared: dict[str, str] = {}
        self.seen_fields: list[str] = []

    def peek(self) -> str:
        return self.tokens[self.pos]

    def take(self) -> str:
        token = self.tokens[self.pos]
        self.pos += 1
        return token

    def expect(self, token: str) -> None:
        assert self.take() == token

    def run(self) -> None:
        self.expect("query")
        if self.peek() == "(":
            self.variable_definitions()
        self.expect("{")
        self.selection("Query")
        assert self.pos == len(self.tokens)

    def variable_definitions(self) -> None:
        self.expect("(")
        while self.peek() != ")":
            self.expect("$")
            name = self.take()
            self.expect(":")
            type_name = self.take()
            if self.peek() == "!":
                type_name += self.take()
            self.declared[name] = type_name
            if self.peek() == ",":
                self.take()
        self.expect(")")

    def arguments(self, field: dict[str, Any], where: str) -> None:
        self.expect("(")
        while self.peek() != ")":
            name = self.take()
            self.expect(":")
            assert name in field["args"], f"{where}: unknown argument {name}"
            if self.peek() == "$":
                self.take()
                var = self.take()
                # A non-null variable may feed a nullable argument, not the other way round.
                declared, wanted = self.declared[var], field["args"][name]
                assert declared in (wanted, f"{wanted}!"), f"{where}({name}) type mismatch"
            else:
                self.take()  # a literal such as 100 or true
            if self.peek() == ",":
                self.take()
        self.expect(")")

    def selection(self, type_name: str) -> None:
        fields = TYPES[type_name]["fields"]
        while self.peek() != "}":
            name = self.take()
            where = f"{type_name}.{name}"
            assert name in fields, f"{where} is not in the introspected schema"
            self.seen_fields.append(where)
            if self.peek() == "(":
                self.arguments(fields[name], where)
            target = base_type(fields[name]["type"])
            if self.peek() == "{":
                self.take()
                assert target in TYPES, f"{target} was not introspected"
                self.selection(target)
        self.expect("}")


@pytest.mark.parametrize("name", sorted(QUERIES))
def test_query_matches_the_introspected_schema(name: str) -> None:
    walker = Walker(QUERIES[name])
    walker.run()
    assert walker.seen_fields


def test_the_walker_catches_a_wrong_field() -> None:
    with pytest.raises(AssertionError, match="Project.nope"):
        Walker("query($id: String!) { project(id: $id) { nope } }").run()


def test_the_walker_catches_a_wrong_argument_type() -> None:
    with pytest.raises(AssertionError, match="type mismatch"):
        Walker("query($id: String) { project(id: $id) { id } }").run()


def test_the_walker_catches_an_unknown_argument() -> None:
    with pytest.raises(AssertionError, match="unknown argument"):
        Walker("query($id: String!) { project(identifier: $id) { id } }").run()


def test_the_domain_target_port_is_introspected_and_queried() -> None:
    assert TYPES["ServiceDomain"]["fields"]["targetPort"]["type"] == "Int"
    walker = Walker(api.Q_INSTANCES)
    walker.run()
    assert "ServiceDomain.targetPort" in walker.seen_fields


def test_builder_enum_values_are_the_ones_the_mapping_knows() -> None:
    from ownyard.importers.railway_map import _BUILDERS

    assert set(TYPES["Builder"]["enum"]) == set(_BUILDERS)


def test_config_schema_names_the_keys_the_file_loader_reads() -> None:
    schema = json.loads((FIXTURES / "config_schema.json").read_text(encoding="utf-8"))
    assert {"builder", "dockerfilePath"} <= set(schema["build_keys"])
    assert {
        "numReplicas",
        "healthcheckPath",
        "cronSchedule",
        "startCommand",
        "region",
        "multiRegionConfig",
    } <= set(schema["deploy_keys"])
    assert "DOCKERFILE" in schema["builder_values"]
    assert "environments" in schema["top_level_keys"]
