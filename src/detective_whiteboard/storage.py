"""Users, projects and whiteboards in MongoDB, database detective_whiteboard.

users {_id, name, name_key, password_hash, created}: name_key is the lowercased name, so names are unique
ignoring case. Passwords are stored only as scrypt hashes.
sessions {_id: random token, user, expires}: a logged-in browser; MongoDB deletes expired ones.
projects {_id, name, owner, members}: a user sees the projects they own or are a member of.
app_state {_id: user, last_whiteboard}: each user's last opened whiteboard.
whiteboards {_id, project_id, name, order, version, chat}: order is the place in the project's list. Its
cards and links are documents in cards and links with its whiteboard_id, the ID the browser gave them and their
order.
"""

import hashlib
import hmac
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from pymongo import ASCENDING, DESCENDING, MongoClient, ReplaceOne, UpdateOne
from pymongo.errors import DuplicateKeyError

DATABASE = "detective_whiteboard"
SESSION_DAYS = 30
SCRYPT = {"n": 2**14, "r": 8, "p": 1}
FORBIDDEN = '/\\:*?"<>|'


class StorageError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Storage:
    def __init__(self, client: MongoClient):
        self.client = client
        self.db = client[DATABASE]
        self.db.projects.create_index([("owner", ASCENDING), ("name", ASCENDING)], unique=True)
        self.db.projects.create_index("members")
        self.db.whiteboards.create_index([("project_id", ASCENDING), ("name", ASCENDING)], unique=True)
        for collection in (self.db.cards, self.db.links):
            collection.create_index([("whiteboard_id", ASCENDING), ("id", ASCENDING)], unique=True)
        self.db.links.create_index([("whiteboard_id", ASCENDING), ("source.card", ASCENDING)])
        self.db.links.create_index([("whiteboard_id", ASCENDING), ("target.card", ASCENDING)])
        self.db.users.create_index("name_key", unique=True)
        self.db.sessions.create_index("expires", expireAfterSeconds=0)

    # ---------- Users and sessions ----------

    def sign_up(self, name, password) -> str:
        name = check_user_name(name)
        if not isinstance(password, str) or len(password) < 8:
            raise StorageError(400, "A password must have at least 8 characters.")
        user_id = new_id()
        try:
            self.db.users.insert_one(
                {"_id": user_id, "name": name, "name_key": name.lower(), "password_hash": hash_password(password), "created": now()}
            )
        except DuplicateKeyError:
            raise StorageError(409, f'The user name "{name}" is taken.')
        return user_id

    def log_in(self, name, password) -> str:
        """The user's ID; the same error for an unknown name and a wrong password."""
        user = self.db.users.find_one({"name_key": str(name).lower()})
        if not user or not isinstance(password, str) or not check_password(password, user["password_hash"]):
            raise StorageError(401, "Wrong user name or password.")
        return user["_id"]

    def start_session(self, user_id) -> str:
        token = secrets.token_urlsafe(32)
        self.db.sessions.insert_one({"_id": token, "user": user_id, "expires": now() + timedelta(days=SESSION_DAYS)})
        return token

    def session_user(self, token) -> dict | None:
        """{"id", "name"} of the user logged in with the session token, or None."""
        session = token and self.db.sessions.find_one({"_id": token, "expires": {"$gt": now()}})
        user = session and self.db.users.find_one({"_id": session["user"]}, {"name": 1})
        return {"id": user["_id"], "name": user["name"]} if user else None

    def end_session(self, token) -> None:
        self.db.sessions.delete_one({"_id": token})

    # ---------- Access ----------

    @staticmethod
    def visible(user) -> dict:
        """The query for the projects the user can open."""
        return {"$or": [{"owner": user}, {"members": user}]}

    def transaction(self, work):
        with self.client.start_session() as session:
            return session.with_transaction(work)

    def project(self, user, project_id, session=None) -> dict:
        found = self.db.projects.find_one({"_id": project_id, **self.visible(user)}, session=session)
        if not found:
            raise StorageError(404, "This project does not exist (any more).")
        return found

    def whiteboard(self, user, board_id, session=None) -> dict:
        found = self.db.whiteboards.find_one({"_id": board_id}, session=session)
        if not found:
            raise StorageError(404, "This whiteboard does not exist (any more).")
        self.project(user, found["project_id"], session)
        return found

    # ---------- Projects ----------

    def list(self, user) -> dict:
        """Every project of the user, sorted by name, with its whiteboards in their order, and the last whiteboard.

        Whiteboards without an order, from before there was one, come first, by name.
        """
        projects = list(self.db.projects.find(self.visible(user), {"name": 1}))
        boards = self.db.whiteboards.find({"project_id": {"$in": [p["_id"] for p in projects]}}, {"name": 1, "project_id": 1, "order": 1})
        by_project = {p["_id"]: [] for p in projects}
        for board in sorted(boards, key=lambda b: (b.get("order", -1), b["name"].lower())):
            by_project[board["project_id"]].append({"id": board["_id"], "name": board["name"]})
        state = self.db.app_state.find_one({"_id": user}) or {}
        last = self.db.whiteboards.find_one({"_id": state.get("last_whiteboard"), "project_id": {"$in": list(by_project)}})
        return {
            "projects": sorted(
                ({"id": p["_id"], "name": p["name"], "boards": by_project[p["_id"]]} for p in projects),
                key=lambda p: p["name"].lower(),
            ),
            "last": {"project": last["project_id"], "board": last["_id"]} if last else None,
        }

    def create_project(self, user, name) -> str:
        project_id = new_id()
        try:
            self.db.projects.insert_one({"_id": project_id, "name": check_name(name), "owner": user, "members": []})
        except DuplicateKeyError:
            raise StorageError(409, f'A project named "{name}" already exists.')
        return project_id

    def rename_project(self, user, project_id, name) -> None:
        self.project(user, project_id)
        try:
            self.db.projects.update_one({"_id": project_id}, {"$set": {"name": check_name(name)}})
        except DuplicateKeyError:
            raise StorageError(409, f'A project named "{name}" already exists.')

    def delete_project(self, user, project_id) -> None:
        def work(session):
            self.project(user, project_id, session)
            board_ids = [b["_id"] for b in self.db.whiteboards.find({"project_id": project_id}, {"_id": 1}, session=session)]
            self.delete_contents(board_ids, session)
            self.db.projects.delete_one({"_id": project_id}, session=session)

        self.transaction(work)

    def order_boards(self, user, project_id, board_ids) -> None:
        """Puts the project's whiteboards in the order of the IDs; IDs that are not in the project are ignored."""
        self.project(user, project_id)
        if not isinstance(board_ids, list) or not board_ids:
            raise StorageError(400, "The request needs the list of whiteboards.")
        self.db.whiteboards.bulk_write(
            [UpdateOne({"_id": board_id, "project_id": project_id}, {"$set": {"order": i}}) for i, board_id in enumerate(board_ids)]
        )

    def project_contents(self, user, project_id) -> dict:
        """What the browser searches in each whiteboard of the project: {"boards": {id: {"cards", "links"}}}."""
        self.project(user, project_id)
        boards = {b["_id"]: {"cards": [], "links": []} for b in self.db.whiteboards.find({"project_id": project_id}, {"_id": 1})}
        query = {"whiteboard_id": {"$in": list(boards)}}
        for kind, fields in (("cards", ["name", "properties"]), ("links", ["source", "target", "message"])):
            for item in self.db[kind].find(query, {"_id": 0, "whiteboard_id": 1, "id": 1, **dict.fromkeys(fields, 1)}).sort("order"):
                boards[item.pop("whiteboard_id")][kind].append(item)
        return {"boards": boards}

    # ---------- Whiteboards ----------

    def read(self, user, board_id) -> dict:
        board = self.whiteboard(user, board_id)
        hidden = {"_id": 0, "whiteboard_id": 0, "order": 0}
        return {
            "version": board.get("version", 1),
            "name": board["name"],
            "cards": list(self.db.cards.find({"whiteboard_id": board_id}, hidden).sort("order")),
            "links": list(self.db.links.find({"whiteboard_id": board_id}, hidden).sort("order")),
            "chat": board.get("chat", []),
        }

    def create(self, user, project_id, data: dict, overwrite: bool) -> str:
        """A new whiteboard at the end of the project from its JSON. With overwrite, one with the same name is
        replaced and keeps its place."""
        name = check_name(data.get("name"))

        def work(session):
            self.project(user, project_id, session)
            existing = self.db.whiteboards.find_one({"project_id": project_id, "name": name}, session=session)
            if existing and not overwrite:
                raise StorageError(409, f'A whiteboard named "{name}" already exists in this project.')
            if existing:
                board_id = existing["_id"]
                self.db.whiteboards.update_one({"_id": board_id}, {"$set": contents(data)}, session=session)
            else:
                board_id = new_id()
                last = self.db.whiteboards.find_one({"project_id": project_id}, sort=[("order", DESCENDING)], session=session) or {}
                self.db.whiteboards.insert_one(
                    {"_id": board_id, "project_id": project_id, "name": name, "order": last.get("order", -1) + 1, **contents(data)},
                    session=session,
                )
            self.write_items(board_id, data, session)
            return board_id

        return self.transaction(work)

    def save(self, user, board_id, data: dict) -> None:
        """Replaces the cards, links and chat. The name changes only through rename."""

        def work(session):
            self.whiteboard(user, board_id, session)
            self.db.whiteboards.update_one({"_id": board_id}, {"$set": contents(data)}, session=session)
            self.write_items(board_id, data, session)

        self.transaction(work)

    def write_items(self, board_id, data: dict, session) -> None:
        for collection, items in ((self.db.cards, data.get("cards", [])), (self.db.links, data.get("links", []))):
            collection.delete_many({"whiteboard_id": board_id, "id": {"$nin": [item["id"] for item in items]}}, session=session)
            if items:
                collection.bulk_write(
                    [
                        ReplaceOne({"whiteboard_id": board_id, "id": item["id"]}, {**item, "whiteboard_id": board_id, "order": i}, upsert=True)
                        for i, item in enumerate(items)
                    ],
                    session=session,
                )

    def rename(self, user, board_id, name) -> None:
        self.whiteboard(user, board_id)
        try:
            self.db.whiteboards.update_one({"_id": board_id}, {"$set": {"name": check_name(name)}})
        except DuplicateKeyError:
            raise StorageError(409, f'A whiteboard named "{name}" already exists in this project.')

    def delete(self, user, board_id) -> None:
        def work(session):
            self.whiteboard(user, board_id, session)
            self.delete_contents([board_id], session)

        self.transaction(work)

    def delete_contents(self, board_ids: list, session) -> None:
        """Deletes whiteboards with their cards and links, and forgets them as anyone's last whiteboard."""
        query = {"whiteboard_id": {"$in": board_ids}}
        self.db.cards.delete_many(query, session=session)
        self.db.links.delete_many(query, session=session)
        self.db.whiteboards.delete_many({"_id": {"$in": board_ids}}, session=session)
        self.db.app_state.update_many({"last_whiteboard": {"$in": board_ids}}, {"$unset": {"last_whiteboard": ""}}, session=session)

    def set_last(self, user, board_id) -> None:
        if board_id:
            self.whiteboard(user, board_id)
        self.db.app_state.update_one({"_id": user}, {"$set": {"last_whiteboard": board_id}}, upsert=True)


def contents(data: dict) -> dict:
    return {"version": data.get("version", 1), "chat": data.get("chat", [])}


def new_id() -> str:
    return uuid.uuid4().hex


def now() -> datetime:
    return datetime.now(timezone.utc)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **SCRYPT)
    return f"scrypt${SCRYPT['n']}${SCRYPT['r']}${SCRYPT['p']}${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    _, n, r, p, salt, digest = stored.split("$")
    actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p))
    return hmac.compare_digest(actual, bytes.fromhex(digest))


def check_user_name(name) -> str:
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", name):
        raise StorageError(400, "A user name has 3 to 32 letters, digits or _ - .")
    return name


def check_name(name) -> str:
    """Names of projects and whiteboards: Export uses a whiteboard's name as the file name."""
    if not isinstance(name, str) or not name.strip() or name != name.strip() or not name.isprintable() or set(name) & set(FORBIDDEN):
        raise StorageError(400, f"A name must not be blank or contain any of: {' '.join(FORBIDDEN)}")
    return name
