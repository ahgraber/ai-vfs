"""Path-policy rules and per-operation access requirements, checked without any store."""

from __future__ import annotations

import pytest
from tests.vfs_world import TRASH_WRITE_REFUSAL

from vfs.access.requirements import (
    POLICY_BY_OPERATION,
    AccessRequirement,
    OperationAccess,
    Scope,
    check_policy,
    copy_access,
    delete_access,
    directory_move_access,
    execute_access,
    file_move_access,
    grant_access,
    read_access,
    require_grantable,
    require_runnable_cwd,
    require_writable,
    rollback_access,
    stat_access,
    versions_access,
    write_access,
)
from vfs.errors import PathRefusedError

_TRASH_EXECUTE_REFUSAL = (
    "Code cannot run with the working directory in the trash. Change to a directory outside the trash "
    "first; deleted files can still be read by their trash paths."
)
_TRASH_GRANT_ADVICE = "Restore it by moving it out of the trash, then grant access on the path you restored it to."
_TRASH_GRANT_REFUSAL = (
    "Access cannot be granted on the trash: a deleted file keeps the access of the place it came from. "
    + _TRASH_GRANT_ADVICE
)

_ENTRY = "/.trash/01ABC/plan.md"


def _single(path: str, *, operation: str) -> OperationAccess:
    return OperationAccess(requirements=(AccessRequirement(path=path, operation=operation),))


def test_each_operation_type_has_exactly_its_rules():
    expected = {
        "read": (),
        "write": (require_writable,),
        "delete": (),
        "execute": (require_runnable_cwd,),
        "admin": (require_grantable,),
    }
    assert dict(POLICY_BY_OPERATION) == expected


@pytest.mark.parametrize(
    ("operation", "path", "message"),
    [
        ("write", _ENTRY, TRASH_WRITE_REFUSAL),
        ("write", "/.trash", TRASH_WRITE_REFUSAL),
        ("execute", "/.trash/01ABC/", _TRASH_EXECUTE_REFUSAL),
        ("execute", "/.trash", _TRASH_EXECUTE_REFUSAL),
        ("admin", _ENTRY, f"plan.md is in the trash. {_TRASH_GRANT_ADVICE}"),
        ("admin", "/.trash/01ABC/", _TRASH_GRANT_REFUSAL),
        ("admin", "/.trash/", _TRASH_GRANT_REFUSAL),
    ],
)
def test_trash_rule_refuses_with_its_message(operation, path, message):
    with pytest.raises(PathRefusedError) as raised:
        check_policy(_single(path, operation=operation))
    assert str(raised.value) == message


@pytest.mark.parametrize("operation", ["read", "delete"])
def test_read_and_delete_accept_a_trash_path(operation):
    assert check_policy(_single(_ENTRY, operation=operation)) is None


@pytest.mark.parametrize("operation", sorted(POLICY_BY_OPERATION))
@pytest.mark.parametrize("path", ["/w/a.md", "/w/", "/", "/.trashy/a.md"])
def test_rules_accept_a_path_outside_the_trash(operation, path):
    assert check_policy(_single(path, operation=operation)) is None


@pytest.mark.parametrize(
    ("src", "dst", "message"),
    [
        (
            "/a.md",
            "/b/",
            "move source and destination must both be directory prefixes (ending in '/') "
            "or both be file paths: '/a.md' -> '/b/'",
        ),
        (
            "/a/",
            "/b.md",
            "move source and destination must both be directory prefixes (ending in '/') "
            "or both be file paths: '/a/' -> '/b.md'",
        ),
        ("/x/", "/x/y/", "move destination is inside its own source: '/x/' -> '/x/y/'"),
        ("/", "/x/", "move destination is inside its own source: '/' -> '/x/'"),
        (
            "/.trash/01ABC/",
            "/restored/",
            "trash entries are restored one file at a time, not as a directory: '/.trash/01ABC/'",
        ),
        ("/w/", "/.trash/x/", TRASH_WRITE_REFUSAL),
        # Several rules refuse these; the first in order decides: the destination's write rule,
        # then the mixed kinds, then the destination inside its source, then the trash source.
        ("/a/", "/.trash/x.md", TRASH_WRITE_REFUSAL),
        ("/.trash/a/", "/.trash/a/b/", TRASH_WRITE_REFUSAL),
        (
            "/.trash/a/",
            "/b.md",
            "move source and destination must both be directory prefixes (ending in '/') "
            "or both be file paths: '/.trash/a/' -> '/b.md'",
        ),
    ],
)
@pytest.mark.parametrize("build", [file_move_access, directory_move_access])
def test_move_rules_refuse_their_case_in_order(build, src, dst, message):
    with pytest.raises(PathRefusedError) as raised:
        check_policy(build(src=src, dst=dst))
    assert str(raised.value) == message


@pytest.mark.parametrize(
    ("build", "src", "dst"),
    [(file_move_access, "/a.md", "/b.md"), (file_move_access, _ENTRY, "/a.md"), (directory_move_access, "/a/", "/b/")],
)
def test_move_rules_accept_a_valid_move(build, src, dst):
    assert check_policy(build(src=src, dst=dst)) is None


def _requirement(path: str, *, operation: str, scope: Scope = Scope.PATH) -> AccessRequirement:
    return AccessRequirement(path=path, operation=operation, scope=scope)


@pytest.mark.parametrize(
    ("access", "requirements"),
    [
        (stat_access("/a.md"), [_requirement("/a.md", operation="read")]),
        (read_access("/a.md"), [_requirement("/a.md", operation="read")]),
        (versions_access("/a.md"), [_requirement("/a.md", operation="read")]),
        (write_access("/a.md"), [_requirement("/a.md", operation="write")]),
        (delete_access("/a.md"), [_requirement("/a.md", operation="delete")]),
        (rollback_access("/a.md"), [_requirement("/a.md", operation="write")]),
        (
            copy_access(src="/a.md", dst="/b.md"),
            [_requirement("/a.md", operation="read"), _requirement("/b.md", operation="write")],
        ),
        (
            file_move_access(src="/a.md", dst="/b.md"),
            [
                _requirement("/a.md", operation="read"),
                _requirement("/a.md", operation="delete"),
                _requirement("/b.md", operation="write"),
            ],
        ),
        (
            directory_move_access(src="/a/", dst="/b/"),
            [
                _requirement("/a/", operation="read", scope=Scope.SUBTREE),
                _requirement("/a/", operation="delete", scope=Scope.SUBTREE),
                _requirement("/b/", operation="write", scope=Scope.SUBTREE),
            ],
        ),
        (execute_access("/w"), [_requirement("/w/", operation="execute"), _requirement("/w/", operation="read")]),
        (execute_access("/w/"), [_requirement("/w/", operation="execute"), _requirement("/w/", operation="read")]),
        (grant_access("/w/"), [_requirement("/w/", operation="admin")]),
    ],
)
def test_builder_returns_its_requirements_in_decision_order(access, requirements):
    assert list(access.requirements) == requirements
