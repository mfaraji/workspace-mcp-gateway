"""Drive folder sharing: the stored setting, scope enforcement in every tool, and the routes."""

from __future__ import annotations

import re
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from googleapiclient.errors import HttpError

from gateway.providers.base import CallContext
from gateway.providers.google.drive import common, read, scope, sharing, write
from gateway.providers.google.drive.scope import UNLIMITED, DriveScope
from gateway.providers.registry import ToolError

FOLDER = "application/vnd.google-apps.folder"
SHORTCUT = "application/vnd.google-apps.shortcut"

# root
# ├── shared/            (chosen)
# │   ├── a.txt
# │   ├── sub/
# │   │   └── deep.txt
# │   └── link -> secret.txt   (shortcut to a file outside)
# ├── private/
# │   └── secret.txt
# └── loose.txt
# shared drive "sd1"
# └── team.txt
TREE = {
    "root": {"id": "root", "name": "My Drive", "mimeType": FOLDER},
    "shared": {"id": "shared", "name": "Shared", "mimeType": FOLDER, "parents": ["root"]},
    "sub": {"id": "sub", "name": "Sub", "mimeType": FOLDER, "parents": ["shared"]},
    "private": {"id": "private", "name": "Private", "mimeType": FOLDER, "parents": ["root"]},
    "a": {"id": "a", "name": "a.txt", "mimeType": "text/plain", "size": "3", "parents": ["shared"]},
    "deep": {
        "id": "deep", "name": "deep.txt", "mimeType": "text/plain", "size": "3",
        "parents": ["sub"],
    },
    "secret": {
        "id": "secret", "name": "secret.txt", "mimeType": "text/plain", "size": "3",
        "parents": ["private"],
    },
    "loose": {"id": "loose", "name": "loose.txt", "mimeType": "text/plain", "parents": ["root"]},
    "link": {
        "id": "link", "name": "link", "mimeType": SHORTCUT, "parents": ["shared"],
        "shortcutDetails": {"targetId": "secret"},
    },
    "sd1": {"id": "sd1", "name": "Drive", "mimeType": FOLDER, "driveId": "sd1"},
    "team": {
        "id": "team", "name": "team.txt", "mimeType": "text/plain", "parents": ["sd1"],
        "driveId": "sd1",
    },
}  # fmt: skip


def _http_error(status=404):
    return HttpError(SimpleNamespace(status=status, reason="x"), b"{}", uri="https://x.invalid")


class _Req:
    def __init__(self, fn):
        self.fn = fn

    def execute(self):
        return self.fn()


class _Files:
    def __init__(self, drive):
        self.drive = drive

    def get(self, fileId, **_kw):
        self.drive.calls.append(("get", fileId))

        def run():
            if fileId not in self.drive.tree:
                raise _http_error(404)
            return dict(self.drive.tree[fileId])

        return _Req(run)

    def list(self, q, pageSize=100, pageToken=None, **_kw):
        self.drive.calls.append(("list", q))

        def run():
            parents = set(re.findall(r"'([^']+)' in parents", q))
            name = re.search(r"name contains '([^']*)'", q)
            items = []
            for item in self.drive.tree.values():
                if parents and not parents & set(item.get("parents") or []):
                    continue
                is_folder = item["mimeType"] == FOLDER
                if f"mimeType = '{FOLDER}'" in q and not is_folder:
                    continue
                if f"mimeType != '{FOLDER}'" in q and is_folder:
                    continue
                if name and name.group(1) not in item["name"]:
                    continue
                items.append(dict(item))
            start = int(pageToken or 0)
            page = items[start : start + pageSize]
            out = {"files": page}
            if start + pageSize < len(items):
                out["nextPageToken"] = str(start + pageSize)
            return out

        return _Req(run)

    def update(self, **kw):
        self.drive.calls.append(("update", kw["fileId"]))
        return _Req(lambda: {"id": kw["fileId"], "trashed": True, "name": "x"})

    def create(self, **kw):
        self.drive.calls.append(("create", kw["body"].get("parents")))
        return _Req(lambda: {"id": "new", "name": kw["body"]["name"], "mimeType": "text/plain"})

    def copy(self, **kw):
        self.drive.calls.append(("copy", kw["fileId"]))
        return _Req(lambda: {"id": "copy", "name": "c", "mimeType": "text/plain"})

    def get_media(self, fileId, **_kw):
        return _Req(lambda: b"hey")


class _Drives:
    def __init__(self, drive):
        self.drive = drive

    def get(self, driveId, **_kw):
        return _Req(lambda: {"id": driveId, "name": f"Team {driveId}"})

    def list(self, **_kw):
        return _Req(lambda: {"drives": [{"id": "sd1", "name": "Team"}, {"id": "sd2", "name": "X"}]})


class _Permissions:
    def list(self, **_kw):
        return _Req(lambda: {"permissions": [{"id": "p", "type": "user", "role": "owner"}]})

    def create(self, **_kw):
        return _Req(lambda: {"id": "p2", "type": "user", "role": "reader"})


class FakeDrive:
    def __init__(self):
        self.tree = {k: dict(v) for k, v in TREE.items()}
        self.calls: list[tuple[str, object]] = []

    def files(self):
        return _Files(self)

    def drives(self):
        return _Drives(self)

    def permissions(self):
        return _Permissions()

    def revisions(self):
        return SimpleNamespace(list=lambda **_kw: _Req(lambda: {"revisions": []}))


def _scope(*folders: tuple[str, str | None]) -> DriveScope:
    return DriveScope(
        sharing.Sharing(
            sharing.MODE_FOLDERS,
            tuple(sharing.SharedFolder(id=f, name=f.title(), drive_id=d) for f, d in folders),
        )
    )


@pytest.fixture(autouse=True)
def _clear_tree_cache():
    scope.clear_cache()
    yield
    scope.clear_cache()


@pytest.fixture
def ctx():
    return CallContext(user_id=uuid.uuid4(), external_user_id="u", request_id="r")


@pytest.fixture
def drive():
    return FakeDrive()


def _patch(monkeypatch, drive, sc):
    monkeypatch.setattr(read, "drive_access", lambda _s, _c: (drive, sc))
    monkeypatch.setattr(write, "drive_write_access", lambda _s, _c: (drive, sc))


# --- stored setting ------------------------------------------------------------------------


def test_default_is_whole_drive_and_folders_are_parsed():
    assert sharing.get_sharing(None).mode == sharing.MODE_ALL
    assert not sharing.get_sharing({}).limited
    got = sharing.get_sharing(
        {"drive_sharing": {"mode": "folders", "folders": [{"id": "f", "name": "F"}, 3, {}]}}
    )
    assert got.limited and got.folder_ids == {"f"}
    # A folders setting without usable folders shares nothing, never everything.
    empty = sharing.get_sharing({"drive_sharing": {"mode": "folders", "folders": []}})
    assert empty.limited and not empty.folders


def test_normalize_ids_validates():
    assert sharing.normalize_ids("all", None) == ("all", [])
    assert sharing.normalize_ids("folders", ["a", " a ", "b"]) == ("folders", ["a", "b"])
    for mode, ids in (("folders", []), ("labels", ["a"]), ("folders", ["x"] * 0)):
        with pytest.raises(ValueError):
            sharing.normalize_ids(mode, ids)
    with pytest.raises(ValueError):
        sharing.normalize_ids("folders", [f"id{i}" for i in range(sharing.MAX_FOLDERS + 1)])


def test_page_token_round_trip_and_rejects_foreign_tokens():
    assert scope.decode_token(scope.encode_token(2, "g")) == (2, "g")
    assert scope.decode_token(None) == (0, None)
    for bad in ("google-token", "s1.!!!", scope.TOKEN_PREFIX + "e30"):
        with pytest.raises(ValueError):
            scope.decode_token(bad)


# --- reads ---------------------------------------------------------------------------------


def test_unlimited_scope_keeps_whole_drive_behaviour(monkeypatch, ctx, drive):
    _patch(monkeypatch, drive, UNLIMITED)
    got = read.read_file_content(read.FileIdInput(file_id="secret"), ctx, None)
    assert got["content"] == "hey"


def test_files_in_shared_folder_and_subfolders_are_readable(monkeypatch, ctx, drive):
    _patch(monkeypatch, drive, _scope(("shared", None)))
    for fid in ("a", "deep"):
        assert read.read_file_content(read.FileIdInput(file_id=fid), ctx, None)["content"] == "hey"
    meta = read.get_drive_file_metadata(read.GetFileMetadataInput(file_id="shared"), ctx, None)
    assert meta["id"] == "shared"


@pytest.mark.parametrize("fid", ["secret", "loose", "private", "root", "missing", "link"])
def test_anything_outside_is_not_found(monkeypatch, ctx, drive, fid):
    _patch(monkeypatch, drive, _scope(("shared", None)))
    for call in (
        lambda: read.read_file_content(read.FileIdInput(file_id=fid), ctx, None),
        lambda: read.get_drive_file_metadata(read.GetFileMetadataInput(file_id=fid), ctx, None),
        lambda: read.get_file_permissions(read.FileIdInput(file_id=fid), ctx, None),
        lambda: read.list_file_revisions(read.ListRevisionsInput(file_id=fid), ctx, None),
        lambda: read.download_file_content(read.FileIdInput(file_id=fid), ctx, None),
    ):
        with pytest.raises(ToolError) as err:
            call()
        assert err.value.error_code == "not_found"


def test_search_only_returns_files_in_the_shared_tree(monkeypatch, ctx, drive):
    _patch(monkeypatch, drive, _scope(("shared", None)))
    got = read.search_drive_files(read.SearchFilesInput(query=""), ctx, None)
    by_id = {f["id"]: f for f in got["files"]}
    assert set(by_id) == {"a", "deep", "link"}
    # The shortcut points outside: it is shown as broken, never with the target's details.
    assert by_id["link"]["selectable"] is False
    assert by_id["link"]["unselectable_reason"] == "broken_shortcut"
    assert by_id["link"]["source_mime_type"] == SHORTCUT
    assert got["next_page_token"] is None


def test_recent_files_are_scoped(monkeypatch, ctx, drive):
    _patch(monkeypatch, drive, _scope(("sub", None)))
    got = read.list_recent_files(read.ListRecentFilesInput(), ctx, None)
    assert [f["id"] for f in got["files"]] == ["deep"]


def test_listing_pages_across_parent_chunks(monkeypatch, ctx, drive):
    monkeypatch.setattr(common, "PARENTS_PER_QUERY", 1)
    _patch(monkeypatch, drive, _scope(("shared", None)))
    seen, token = [], None
    for _ in range(10):
        got = read.search_drive_files(
            read.SearchFilesInput(query="", page_size=1, page_token=token), ctx, None
        )
        seen += [f["id"] for f in got["files"]]
        token = got["next_page_token"]
        if not token:
            break
        assert token.startswith(scope.TOKEN_PREFIX)
    assert sorted(seen) == ["a", "deep", "link"]


def test_foreign_page_token_is_invalid_input(monkeypatch, ctx, drive):
    _patch(monkeypatch, drive, _scope(("shared", None)))
    with pytest.raises(ToolError) as err:
        read.search_drive_files(read.SearchFilesInput(page_token="raw-google"), ctx, None)
    assert err.value.error_code == "invalid_input"


def test_folder_tree_is_capped_and_reported_incomplete(monkeypatch, drive):
    monkeypatch.setattr(scope, "MAX_TREE_FOLDERS", 1)
    ids, truncated = _scope(("shared", None)).folder_tree(drive)
    assert ids == ("shared",) and truncated


def test_folder_tree_is_cached_per_connection(drive):
    sc = DriveScope(_scope(("shared", None)).sharing, cache_key="conn-1")
    sc.folder_tree(drive)
    lists = sum(1 for c in drive.calls if c[0] == "list")
    sc.folder_tree(drive)
    assert sum(1 for c in drive.calls if c[0] == "list") == lists


def test_shared_drive_root_shares_its_files_and_filters_drive_tools(monkeypatch, ctx, drive):
    _patch(monkeypatch, drive, _scope(("sd1", "sd1")))
    got = read.read_file_content(read.FileIdInput(file_id="team"), ctx, None)
    assert got["content"] == "hey"
    drives = read.list_shared_drives(read.ListSharedDrivesInput(), ctx, None)["drives"]
    assert [d["id"] for d in drives] == ["sd1"]
    read.get_shared_drive_metadata(read.SharedDriveInput(drive_id="sd1"), ctx, None)
    with pytest.raises(ToolError) as err:
        read.get_shared_drive_metadata(read.SharedDriveInput(drive_id="sd2"), ctx, None)
    assert err.value.error_code == "not_found"


def test_folder_outside_my_drive_hides_other_shared_drives(monkeypatch, ctx, drive):
    _patch(monkeypatch, drive, _scope(("shared", None)))
    assert read.list_shared_drives(read.ListSharedDrivesInput(), ctx, None)["drives"] == []


# --- writes --------------------------------------------------------------------------------


def test_create_needs_a_parent_inside_the_shared_folders(monkeypatch, ctx, drive):
    _patch(monkeypatch, drive, _scope(("shared", None)))
    with pytest.raises(ToolError) as err:
        write.create_file(write.CreateFileInput(name="n", content="x"), ctx, None)
    assert err.value.error_code == "invalid_input" and "Shared (id shared)" in str(err.value)
    with pytest.raises(ToolError) as err:
        write.create_file(
            write.CreateFileInput(name="n", content="x", parent_id="private"), ctx, None
        )
    assert err.value.error_code == "not_found"
    write.create_file(write.CreateFileInput(name="n", content="x", parent_id="sub"), ctx, None)
    assert ("create", ["sub"]) in drive.calls


def test_writes_on_files_outside_are_not_found(monkeypatch, ctx, drive):
    _patch(monkeypatch, drive, _scope(("shared", None)))
    for call in (
        lambda: write.trash_file(write.TrashFileInput(file_id="secret"), ctx, None),
        lambda: write.copy_file(write.CopyFileInput(file_id="secret"), ctx, None),
        lambda: write.update_file(write.UpdateFileInput(file_id="secret", name="x"), ctx, None),
        lambda: write.share_file(
            write.ShareFileInput(file_id="secret", email="a@b.co", role="reader"), ctx, None
        ),
        lambda: write.request_access(write.RequestAccessInput(file_id="secret"), ctx, None),
        # Moving or copying an inside file to a folder outside is refused too.
        lambda: write.update_file(
            write.UpdateFileInput(file_id="a", parent_id="private"), ctx, None
        ),
        lambda: write.copy_file(write.CopyFileInput(file_id="a", parent_id="private"), ctx, None),
    ):
        with pytest.raises(ToolError) as err:
            call()
        assert err.value.error_code == "not_found"
    assert not [c for c in drive.calls if c[0] in {"update", "copy", "create"}]


def test_shared_folders_themselves_cannot_be_trashed_or_moved(monkeypatch, ctx, drive):
    _patch(monkeypatch, drive, _scope(("shared", None)))
    for call in (
        lambda: write.trash_file(write.TrashFileInput(file_id="shared"), ctx, None),
        lambda: write.update_file(
            write.UpdateFileInput(file_id="shared", parent_id="sub"), ctx, None
        ),
    ):
        with pytest.raises(ToolError) as err:
            call()
        assert err.value.error_code == "forbidden"
    write.update_file(write.UpdateFileInput(file_id="shared", name="Renamed"), ctx, None)


def test_writes_inside_the_shared_folders_still_work(monkeypatch, ctx, drive):
    _patch(monkeypatch, drive, _scope(("shared", None)))
    assert write.trash_file(write.TrashFileInput(file_id="deep"), ctx, None)["trashed"]
    write.copy_file(write.CopyFileInput(file_id="a", parent_id="sub"), ctx, None)
    write.update_file(write.UpdateFileInput(file_id="a", parent_id="sub"), ctx, None)
    got = write.request_access(write.RequestAccessInput(file_id="a"), ctx, None)
    assert got["status"] == "already_has_access"


def test_tool_descriptions_mention_the_folder_limit():
    from gateway.providers.registry import ToolRegistry

    registry = ToolRegistry()
    read.register(registry)
    specs = {s.name: s for s in registry._specs}
    assert "chosen folders" in specs["google_drive_search_files"].description


# --- browser routes ------------------------------------------------------------------------


def _client(monkeypatch, drive, conn):
    from gateway.oauth import drive_sharing as routes

    @contextmanager
    def fake_scope():
        yield None

    monkeypatch.setattr(routes, "request_user", lambda _r: SimpleNamespace(external_user_id="u"))
    monkeypatch.setattr(routes, "session_scope", fake_scope)
    monkeypatch.setattr(routes, "get_or_create_user", lambda *_a: SimpleNamespace(id="user"))
    monkeypatch.setattr(routes, "_drive_connection", lambda *_a: conn)
    monkeypatch.setattr(routes, "build_scoped_drive_service", lambda *_a: drive)
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app)


def _conn(metadata=None):
    return SimpleNamespace(connection_metadata=metadata or {}, provider_email="me@example.com")


def test_route_reports_whole_drive_by_default(monkeypatch, drive):
    client = _client(monkeypatch, drive, _conn())
    got = client.get(f"/oauth/google/connections/{uuid.uuid4()}/drive-sharing").json()
    assert got["sharing"] == {"mode": "all", "folders": []}
    assert got["email"] == "me@example.com"


def test_route_saves_folders_with_names_from_drive(monkeypatch, drive):
    conn = _conn({"other": 1})
    client = _client(monkeypatch, drive, conn)
    url = f"/oauth/google/connections/{uuid.uuid4()}/drive-sharing"
    got = client.put(url, json={"mode": "folders", "folders": ["shared", "sd1", "shared"]})
    assert got.status_code == 200, got.text
    stored = conn.connection_metadata
    assert stored["other"] == 1
    assert stored["drive_sharing"] == {
        "mode": "folders",
        "folders": [
            {"id": "shared", "name": "Shared", "drive_id": None},
            {"id": "sd1", "name": "Team sd1", "drive_id": "sd1"},
        ],
    }


@pytest.mark.parametrize(
    "body, error",
    [
        ({"mode": "folders", "folders": ["a"]}, "unknown_folder"),  # a file, not a folder
        ({"mode": "folders", "folders": ["nope"]}, "unknown_folder"),
        ({"mode": "folders", "folders": []}, "invalid_request"),
        ({"mode": "all"}, "confirmation_required"),
        ({"mode": "everything"}, "invalid_request"),
    ],
)
def test_route_rejects_bad_choices_without_saving(monkeypatch, drive, body, error):
    conn = _conn()
    client = _client(monkeypatch, drive, conn)
    got = client.put(f"/oauth/google/connections/{uuid.uuid4()}/drive-sharing", json=body)
    assert got.status_code == 400 and got.json()["error"] == error
    assert "drive_sharing" not in conn.connection_metadata


def test_route_whole_drive_needs_confirmation(monkeypatch, drive):
    conn = _conn({"drive_sharing": {"mode": "folders", "folders": [{"id": "shared"}]}})
    client = _client(monkeypatch, drive, conn)
    url = f"/oauth/google/connections/{uuid.uuid4()}/drive-sharing"
    assert client.put(url, json={"mode": "all", "confirm": True}).status_code == 200
    assert conn.connection_metadata["drive_sharing"] == {"mode": "all", "folders": []}


def test_route_browses_starting_points_and_subfolders(monkeypatch, drive):
    client = _client(monkeypatch, drive, _conn())
    base = f"/oauth/google/connections/{uuid.uuid4()}/drive-folders"
    top = client.get(base).json()["folders"]
    assert [(f["id"], f["choosable"]) for f in top][:2] == [
        ("my-drive", False),
        ("shared-with-me", False),
    ]
    assert {"id": "sd1", "name": "Team", "choosable": True} in top
    sub = client.get(base, params={"parent": "shared"}).json()["folders"]
    assert sub == [{"id": "sub", "name": "Sub", "choosable": True}]
