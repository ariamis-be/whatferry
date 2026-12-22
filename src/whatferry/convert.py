"""Convert an Android WhatsApp account's history into an iPhone account's chat database.

Input: the decrypted Android msgstore.db, the folder holding that account's
WhatsApp/Media files, and a copy of the target iPhone account's
ChatStorage.sqlite (from a checked backup). Output, in a new private run
folder: a merged ChatStorage.sqlite, the media files laid out the way the
iPhone keeps them (Message/Media/<chat>/<x>/<y>/<uuid>.<ext>), and a report.
Nothing here writes to a phone or a backup; putting the result back is a
separate step.

How rows are filled follows what WhatsApp itself writes, as measured on a
real iPhone (483,345 messages): received 1:1 messages carry the chat's JID
in ZFROMJID, sent ones in ZTOJID; group messages name the group, and
received ones point at a ZWAGROUPMEMBER; ZSORT counts up within a chat;
images keep width and height in ZLATITUDE/ZLONGITUDE; captions sit in the
media row's ZTITLE. Values WhatsApp sets the same on (nearly) every row are
copied as constants.

Converted: text, images, videos, audio and voice notes, documents, GIFs,
stickers, locations, contact cards, deleted-message placeholders, quoted
replies and emoji reactions, into chats matched by JID (an Android privacy
ID, "@lid", is matched by the phone number it maps to). Not converted yet,
and counted in the report: polls, calls, system notices and other add-ons.
"""

import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
import uuid
from collections import Counter
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from whatferry import compat, schema, sqlite_summary, workdir

APPLE_EPOCH = 978307200

# Android message_type -> iPhone ZMESSAGETYPE.
TYPES = {
    0: 0,    # text
    1: 1,    # image
    3: 2,    # video
    2: 3,    # audio and voice notes
    4: 4,    # contact card
    5: 5,    # location
    9: 8,    # document
    13: 11,  # GIF
    15: 14,  # deleted ("This message was deleted")
    20: 15,  # sticker
}
MEDIA_TYPES = {1, 2, 3, 4, 5, 8, 11, 15}  # iPhone types that have a media row
SESSION_1TO1, SESSION_GROUP = 0, 1

# What WhatsApp writes on (nearly) every row of each kind.
MESSAGE_CONSTANTS = {
    "Z_OPT": 2, "ZCHILDMESSAGESDELIVEREDCOUNT": 0, "ZCHILDMESSAGESPLAYEDCOUNT": 0, "ZCHILDMESSAGESREADCOUNT": 0,
    "ZDATAITEMVERSION": 3, "ZENCRETRYCOUNT": 0, "ZFILTEREDRECIPIENTCOUNT": 0, "ZGROUPEVENTTYPE": 2,
    "ZMESSAGEERRORSTATUS": 0, "ZSPOTLIGHTSTATUS": -32768, "ZFLAGS": 16777216,
}
SESSION_CONSTANTS = {
    "Z_OPT": 1, "ZFLAGS": 272, "ZHIDDEN": 0, "ZIDENTITYVERIFICATIONEPOCH": -1, "ZIDENTITYVERIFICATIONSTATE": 0,
    "ZREMOVED": 0, "ZSPOTLIGHTSTATUS": -5, "ZUNREADCOUNT": 0, "ZCONTACTABID": 0,
}
MEMBER_CONSTANTS = {"Z_OPT": 1, "ZISADMIN": 0, "ZCONTACTABID": 0}
MEDIA_CONSTANTS = {"Z_OPT": 1, "ZMEDIAORIGIN": 0, "ZHACCURACY": 0.0}
STATUS_SENT, STATUS_RECEIVED = 8, 0
# What a quoted message with no text of its own is called on the iPhone.
QUOTE_LABELS = {1: "Photo", 2: "Audio", 3: "Video", 4: "Contact", 5: "Location",
                9: "Document", 13: "GIF", 20: "Sticker"}
OWN_JID = re.compile(r"^\d{6,15}@s\.whatsapp\.net$")


def _pb_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _pb_int(number: int, value: int) -> bytes:
    return _pb_varint(number << 3) + _pb_varint(value)


def _pb_bytes(number: int, value: bytes) -> bytes:
    return _pb_varint(number << 3 | 2) + _pb_varint(len(value)) + value


def _pb_str(number: int, value: str) -> bytes:
    return _pb_bytes(number, value.encode("utf-8"))


def encode_reply(quoted_key_id: str, text: str | None, sender_jid: str | None) -> bytes:
    """The ZWAMEDIAITEM.ZMETADATA protobuf of a reply.

    Same fields WhatsApp writes: 5 = quoted stanza id, 6 = quoted sender JID,
    19 = quoted message proto (1 = text), 211 = 0. Quoted media is written as
    its short label because Android's msgstore does not keep the full proto.
    """
    out = _pb_str(5, quoted_key_id)
    if sender_jid:
        out += _pb_str(6, sender_jid)
    return out + _pb_bytes(19, _pb_str(1, text or "Message")) + _pb_int(211, 0)


def encode_reactions(reactions: list[dict], phone_to_lid: dict[str, str]) -> bytes:
    """The ZWAMESSAGEINFO.ZRECEIPTINFO protobuf holding only reactions.

    Each entry is field 7 { 1 = reaction stanza id, 2 = sender JID (not for
    one's own), 3 = emoji, 4 = timestamp in ms, 5 = 1, 6 = 1 if from me, 7 = 1 }.
    """
    items = b""
    for r in reactions:
        item = _pb_str(1, r["key_id"])
        if r["sender_jid"] and not r["from_me"]:
            item += _pb_str(2, phone_to_lid.get(r["sender_jid"], r["sender_jid"]))
        item += _pb_str(3, r["emoji"]) + _pb_int(4, r["timestamp_ms"]) + _pb_int(5, 1)
        if r["from_me"]:
            item += _pb_int(6, 1)
        items += _pb_bytes(1, item + _pb_int(7, 1))
    return _pb_bytes(7, items)


class ConvertError(Exception):
    pass


@dataclass
class Report:
    android_messages: int = 0
    converted: dict[str, int] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)
    already_there: int = 0
    chats_matched: int = 0
    chats_created: int = 0
    groups_created: int = 0
    members_created: int = 0
    media_rows: int = 0
    media_files_copied: int = 0
    media_files_missing: int = 0
    replies: int = 0
    replies_without_sender: int = 0
    reactions: int = 0
    not_converted_yet: dict[str, int] = field(default_factory=dict)
    checks: dict[str, object] = field(default_factory=dict)
    output: str = ""
    # SHA-256 of the iPhone database the history was merged into. The backup
    # writer refuses a backup whose database no longer matches it.
    source_sha256: str = ""
    account_folder: str | None = None
    # Both databases checked against what whatferry was measured on (compat.py).
    compatibility: list[dict] = field(default_factory=list)
    # Columns whatferry doesn't know, filled with the value WhatsApp's own rows agree on.
    filled: dict[str, object] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return asdict(self)


def compatible(*checks: compat.Compat) -> list[dict]:
    """Refuse databases missing a column the conversion uses; pass the rest on, version notes included."""
    missing = [c for c in checks if not c.ok]
    if missing:
        raise ConvertError("; ".join(f"the {c.kind} database is {c.note}" if c.note.startswith("not a ")
                                     else f"the {c.kind} database can't be converted: {c.note}" for c in missing))
    return [c.as_dict() for c in checks]


def apple_time(ms: int | None) -> float | None:
    return ms / 1000 - APPLE_EPOCH if ms else None


class Android:
    """Read-side helpers over a decrypted msgstore.db."""

    def __init__(self, path: Path):
        self.db = sqlite3.connect(sqlite_summary.read_only_uri(path), uri=True)
        self.db.row_factory = sqlite3.Row
        self.jids = {r["_id"]: r for r in self.db.execute("SELECT _id, user, server, raw_string FROM jid")}
        self.lid_to_phone = dict(self.db.execute("SELECT lid_row_id, jid_row_id FROM jid_map")) \
            if self.table("jid_map") else {}
        self.phone_to_lid = {phone: lid for lid, phone in self.lid_to_phone.items()}
        own = self.db.execute("SELECT value FROM props WHERE key = 'user_push_name'").fetchone()
        self.own_name = own[0] if own else None

    def jid(self, row_id: int | None) -> str | None:
        """A JID as the iPhone writes it; privacy IDs become the phone JID they map to."""
        row = self.jids.get(row_id)
        if row is None:
            return None
        if row["server"] == "lid" and row_id in self.lid_to_phone:
            row = self.jids.get(self.lid_to_phone[row_id], row)
        if row["user"] and row["server"] in ("s.whatsapp.net", "lid", "g.us"):
            return f"{row['user']}@{row['server']}"
        return None

    def lid(self, row_id: int | None) -> str | None:
        """The privacy-ID form of a contact, when Android knows it."""
        row = self.jids.get(row_id)
        if row is None:
            return None
        if row["server"] == "lid":
            return f"{row['user']}@lid"
        lid_row = self.jids.get(self.phone_to_lid.get(row_id))
        return f"{lid_row['user']}@lid" if lid_row else None

    def raw_jid(self, row_id: int | None) -> str | None:
        """A JID exactly as the jid row stores it (keeping @lid as @lid)."""
        row = self.jids.get(row_id)
        if row is None or not row["user"]:
            return None
        return row["raw_string"] or f"{row['user']}@{row['server']}"

    def phone_to_lid_jids(self) -> dict[str, str]:
        """{phone JID: LID JID} from jid_map, for reply/reaction sender fields."""
        out: dict[str, str] = {}
        for lid_row, phone_row in self.lid_to_phone.items():
            phone, lid = self.jids.get(phone_row), self.jids.get(lid_row)
            if phone and lid and phone["user"] and lid["user"] and lid["server"] == "lid":
                out[f"{phone['user']}@{phone['server']}"] = f"{lid['user']}@{lid['server']}"
        return out

    def columns(self, table: str) -> set[str]:
        return {r[1] for r in self.db.execute(f"PRAGMA table_info('{table}')")}

    def table(self, name: str) -> bool:
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def display_number(jid: str) -> str:
    user = jid.split("@")[0]
    return f"+{user}" if jid.endswith("@s.whatsapp.net") else user


class Target:
    """Write-side helpers over the copy of the iPhone's ChatStorage.sqlite."""

    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.ent = {r["Z_NAME"]: r["Z_ENT"] for r in self.db.execute("SELECT Z_ENT, Z_NAME FROM Z_PRIMARYKEY")}
        missing = {"WAChatSession", "WAMessage", "WAMediaItem", "WAGroupMember", "WAGroupInfo"} - self.ent.keys()
        if missing:
            raise ConvertError(f"not a WhatsApp ChatStorage database (missing {', '.join(sorted(missing))})")
        tables = {"WAChatSession": "ZWACHATSESSION", "WAMessage": "ZWAMESSAGE", "WAMediaItem": "ZWAMEDIAITEM",
                  "WAGroupMember": "ZWAGROUPMEMBER", "WAGroupInfo": "ZWAGROUPINFO"}
        self.has_message_info = "WAMessageInfo" in self.ent and bool(
            self.db.execute("PRAGMA table_info('ZWAMESSAGEINFO')").fetchall())
        if self.has_message_info:
            tables["WAMessageInfo"] = "ZWAMESSAGEINFO"
        self.next_pk = {name: (self.db.execute(f"SELECT max(Z_PK) FROM {table}").fetchone()[0] or 0) + 1
                        for name, table in tables.items()}
        # A JID can have a deleted or hidden session left beside the live one:
        # listed first, so the live one is the one kept.
        self.sessions = {r["ZCONTACTJID"]: r["Z_PK"] for r in self.db.execute(
            "SELECT Z_PK, ZCONTACTJID FROM ZWACHATSESSION "
            "ORDER BY coalesce(ZREMOVED, 0) DESC, coalesce(ZHIDDEN, 0) DESC, Z_PK")}
        self.members = {(r["ZCHATSESSION"], r["ZMEMBERJID"]): r["Z_PK"]
                        for r in self.db.execute("SELECT Z_PK, ZCHATSESSION, ZMEMBERJID FROM ZWAGROUPMEMBER")}
        self.stanzas = {(r[0], r[1]) for r in self.db.execute("SELECT ZCHATSESSION, ZSTANZAID FROM ZWAMESSAGE")}
        # Columns newer than whatferry's snapshots, filled the way WhatsApp's own rows are.
        known = schema.known_columns("ios")
        self.fill = {t: schema.neighbour_values(self.db, t, known.get(t))
                     for t in ("ZWACHATSESSION", "ZWAMESSAGE", "ZWAMEDIAITEM", "ZWAGROUPMEMBER", "ZWAGROUPINFO")}

    def pk(self, entity: str) -> int:
        value = self.next_pk[entity]
        self.next_pk[entity] += 1
        return value

    def insert(self, table: str, values: dict) -> None:
        values = self.fill.get(table, {}) | values
        cols = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        self.db.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", list(values.values()))


def _normalise_owner_jid(value: str | None) -> str | None:
    owner = (value or "").strip()
    if not owner:
        return None
    if "@" not in owner:
        owner = f"{owner}@s.whatsapp.net"
    if not (OWN_JID.match(owner) or re.fullmatch(r"\d+@lid", owner)):
        raise ConvertError("--owner-jid must be a phone JID like 1234567890@s.whatsapp.net, its digits, or a @lid")
    return owner


def _iphone_phone_to_lid(ios_db: Path) -> dict[str, str]:
    """{phone JID: @lid} from the iPhone account's LID.sqlite beside its ChatStorage, when extracted."""
    out: dict[str, str] = {}
    lid_db = ios_db.with_name("LID.sqlite")
    if not lid_db.is_file():
        return out
    try:
        with closing(sqlite3.connect(sqlite_summary.read_only_uri(lid_db), uri=True)) as db:
            for ident, phone in db.execute(
                    "SELECT ZIDENTIFIER, ZPHONENUMBER FROM ZWAZACCOUNT WHERE ZPHONENUMBER IS NOT NULL"):
                digits = re.sub(r"\D", "", str(phone or ""))
                if digits and ident and str(ident).endswith("@lid"):
                    out.setdefault(f"{digits}@s.whatsapp.net", str(ident))
    except sqlite3.Error:
        return {}
    return out


def convert(android_db: Path, ios_db: Path, media_root: Path | None, account_folder: str | None = None,
            android_app: str | None = None, owner_jid: str | None = None) -> tuple[Report, Path]:
    """Merge the Android history into a copy of the iPhone account's ChatStorage.sqlite.

    owner_jid is the account's own phone JID (or digits, or @lid); it is the
    sender written on quoted replies to one's own messages. Without it those
    replies are still converted, with no sender on the quote.
    """
    owner = _normalise_owner_jid(owner_jid)
    checked = compatible(compat.check_android(android_db, android_app), compat.check_ios(ios_db))
    run = workdir.new_run("convert")
    out = run / "files"
    out.mkdir(mode=0o700)
    merged = out / "ChatStorage.sqlite"
    report = Report(output=str(run), source_sha256=workdir.copy_private(ios_db, merged),
                    account_folder=account_folder, compatibility=checked)
    android = Android(android_db)
    target = Target(merged)
    report.filled = {f"{t}.{c}": v for t, values in target.fill.items() for c, v in values.items()}
    # Files land where the account keeps them: data/<id>/Message/Media for a
    # further account, Message/Media for the main one.
    media_out = out / (account_folder or "") / "Message" / "Media"
    phone_to_lid = android.phone_to_lid_jids()
    for phone, lid in _iphone_phone_to_lid(ios_db).items():
        phone_to_lid.setdefault(phone, lid)
    quotes = _load_quotes(android)
    reactions = _load_reactions(android)

    with closing(android.db), closing(target.db):
        target.db.execute("BEGIN")
        sessions = _sessions(android, target, report)
        _messages(android, target, sessions, media_root, media_out, report, owner, phone_to_lid,
                  quotes, reactions)
        touched = sorted(set(sessions.values()))
        _resort(target, touched)
        _session_summaries(target, touched)
        _primary_keys(target)
        target.db.commit()
        report.not_converted_yet = _not_converted(android, report)
        report.checks = check(target.db)
    workdir.write_private(run / "report.json", json.dumps(report.as_dict(), indent=2).encode())
    return report, run


def _load_quotes(android: Android) -> dict[int, dict]:
    """Android message row id -> the message it quotes, from message_quoted."""
    if not android.table("message_quoted"):
        return {}
    cols = android.columns("message_quoted")
    if not {"message_row_id", "key_id"} <= cols:
        return {}
    sender = ("q.sender_jid_row_id" if "sender_jid_row_id" in cols else "NULL")
    sql = (f"SELECT q.message_row_id AS parent, q.key_id AS key_id, "
           f"{'q.from_me' if 'from_me' in cols else 'NULL'} AS from_me, "
           f"{'q.text_data' if 'text_data' in cols else 'NULL'} AS text, "
           f"{'q.message_type' if 'message_type' in cols else 'NULL'} AS mtype, "
           f"j.raw_string AS sender "
           f"FROM message_quoted q LEFT JOIN jid j ON j._id = {sender}")
    out: dict[int, dict] = {}
    for row in android.db.execute(sql):
        if not row["key_id"]:
            continue
        out[row["parent"]] = {"key_id": row["key_id"], "from_me": bool(row["from_me"]),
                              "text": row["text"], "type": row["mtype"], "sender": row["sender"]}
    return out


def _load_reactions(android: Android) -> dict[int, list[dict]]:
    """Android message row id -> reactions on it, from message_add_on + message_add_on_reaction."""
    if not (android.table("message_add_on") and android.table("message_add_on_reaction")):
        return {}
    add_cols, reaction_cols = android.columns("message_add_on"), android.columns("message_add_on_reaction")
    if not ({"_id", "parent_message_row_id", "key_id"} <= add_cols
            and {"message_add_on_row_id", "reaction"} <= reaction_cols):
        return {}
    sender = "a.sender_jid_row_id" if "sender_jid_row_id" in add_cols else "NULL"
    sql = (f"SELECT a.parent_message_row_id AS parent, a.key_id AS key_id, r.reaction AS emoji, "
           f"{'a.from_me' if 'from_me' in add_cols else 'NULL'} AS from_me, "
           f"{'r.sender_timestamp' if 'sender_timestamp' in reaction_cols else 'NULL'} AS ts, "
           f"j.raw_string AS sender "
           f"FROM message_add_on a JOIN message_add_on_reaction r ON r.message_add_on_row_id = a._id "
           f"LEFT JOIN jid j ON j._id = {sender}")
    out: dict[int, list[dict]] = {}
    for row in android.db.execute(sql):
        if not row["emoji"] or not row["key_id"]:
            continue   # an empty reaction means it was taken back
        out.setdefault(row["parent"], []).append({
            "key_id": row["key_id"], "emoji": row["emoji"], "from_me": bool(row["from_me"]),
            "timestamp_ms": int(row["ts"] or 0), "sender_jid": row["sender"]})
    return out


def _sessions(android: Android, target: Target, report: Report) -> dict[int, int]:
    """Android chat row id -> iPhone ZWACHATSESSION pk, matching by JID or creating."""
    out: dict[int, int] = {}
    # Only chats with something to carry over: a chat holding nothing but
    # system notices would arrive on the iPhone empty.
    kinds = ", ".join(str(t) for t in TYPES)
    chats = android.db.execute(
        "SELECT c._id, c.jid_row_id, c.subject, c.archived, c.created_timestamp FROM chat c "
        f"WHERE EXISTS (SELECT 1 FROM message m WHERE m.chat_row_id = c._id AND m.message_type IN ({kinds}) "
        "AND coalesce(m.key_id, '') != '' AND m.timestamp > 0)").fetchall()
    for chat in chats:
        jid = android.jid(chat["jid_row_id"])
        if jid is None or jid.endswith("@broadcast"):
            continue
        group = jid.endswith("@g.us")
        candidates = [jid, android.lid(chat["jid_row_id"])] if not group else [jid]
        existing = next((target.sessions[j] for j in candidates if j and j in target.sessions), None)
        if existing:
            if existing not in out.values():
                report.chats_matched += 1
            out[chat["_id"]] = existing
            continue
        pk = target.pk("WAChatSession")
        target.insert("ZWACHATSESSION", SESSION_CONSTANTS | {
            "Z_PK": pk, "Z_ENT": target.ent["WAChatSession"], "ZARCHIVED": int(bool(chat["archived"])),
            "ZSESSIONTYPE": SESSION_GROUP if group else SESSION_1TO1, "ZMESSAGECOUNTER": 0,
            "ZCONTACTJID": jid, "ZPARTNERNAME": (chat["subject"] if group else None) or display_number(jid),
        })
        target.sessions[jid] = pk
        report.chats_created += 1
        if group:
            info = target.pk("WAGroupInfo")
            target.insert("ZWAGROUPINFO", {
                "Z_PK": info, "Z_ENT": target.ent["WAGroupInfo"], "Z_OPT": 1, "ZSTATE": 0, "ZCHATSESSION": pk,
                "ZCREATIONDATE": apple_time(chat["created_timestamp"]),
            })
            target.db.execute("UPDATE ZWACHATSESSION SET ZGROUPINFO = ? WHERE Z_PK = ?", (info, pk))
            report.groups_created += 1
        out[chat["_id"]] = pk
    return out


def _member(android: Android, target: Target, session: int, sender_row: int, report: Report) -> int | None:
    jid = android.jid(sender_row)
    if jid is None:
        return None
    for candidate in (android.lid(sender_row), jid):
        if candidate and (session, candidate) in target.members:
            return target.members[(session, candidate)]
    pk = target.pk("WAGroupMember")
    # Not in the group's current list: a past member, shown by number.
    target.insert("ZWAGROUPMEMBER", MEMBER_CONSTANTS | {
        "Z_PK": pk, "Z_ENT": target.ent["WAGroupMember"], "ZISACTIVE": 0, "ZCHATSESSION": session,
        "ZMEMBERJID": jid, "ZCONTACTNAME": display_number(jid),
    })
    target.members[(session, jid)] = pk
    report.members_created += 1
    return pk


def _messages(android: Android, target: Target, sessions: dict[int, int], media_root: Path | None,
              media_out: Path, report: Report, owner_jid: str | None = None,
              phone_to_lid: dict[str, str] | None = None, quotes: dict[int, dict] | None = None,
              reactions: dict[int, list[dict]] | None = None) -> None:
    has = {t: android.table(t) for t in ("message_media", "message_location", "message_vcard")}
    rows = android.db.execute(
        "SELECT m._id, m.chat_row_id, m.from_me, m.key_id, m.sender_jid_row_id, m.timestamp, m.message_type, "
        "m.text_data, m.starred FROM message m ORDER BY m.chat_row_id, m.timestamp, m._id").fetchall()
    converted, skipped = Counter(), Counter()
    session_jid = {pk: jid for jid, pk in target.sessions.items()}
    phone_to_lid = phone_to_lid or {}
    quotes, reactions = quotes or {}, reactions or {}
    for m in rows:
        report.android_messages += 1
        ios_type = TYPES.get(m["message_type"])
        session = sessions.get(m["chat_row_id"])
        if ios_type is None or session is None or not m["key_id"] or not m["timestamp"]:
            skipped[str(m["message_type"])] += 1
            continue
        if (session, m["key_id"]) in target.stanzas:
            report.already_there += 1
            continue
        chat_jid = session_jid[session]
        group = chat_jid.endswith("@g.us")
        from_me = bool(m["from_me"])
        member = None
        if group and not from_me and m["sender_jid_row_id"]:
            member = _member(android, target, session, m["sender_jid_row_id"], report)
        sender_jid = android.jid(m["sender_jid_row_id"]) if group and not from_me else chat_jid

        quote = quotes.get(m["_id"])
        reply_meta = None
        if quote:
            if quote["from_me"]:
                reply_sender = owner_jid
            else:
                reply_sender = quote["sender"] or (None if group else chat_jid)
            if not reply_sender:
                report.replies_without_sender += 1
            label = quote["text"] or QUOTE_LABELS.get(int(quote["type"] or 0), "Message")
            reply_meta = encode_reply(quote["key_id"], label,
                                      phone_to_lid.get(reply_sender, reply_sender) if reply_sender else None)
            report.replies += 1

        pk = target.pk("WAMessage")
        values = MESSAGE_CONSTANTS | {
            "Z_PK": pk, "Z_ENT": target.ent["WAMessage"], "ZISFROMME": int(from_me),
            "ZMESSAGESTATUS": STATUS_SENT if from_me else STATUS_RECEIVED, "ZMESSAGETYPE": ios_type,
            "ZCHATSESSION": session, "ZGROUPMEMBER": member, "ZMESSAGEDATE": apple_time(m["timestamp"]),
            "ZFROMJID": None if from_me else chat_jid, "ZTOJID": chat_jid if from_me else None,
            "ZSTANZAID": m["key_id"], "ZSTARRED": 1 if m["starred"] else None,
            "ZPUSHNAME": android.own_name if from_me else display_number(sender_jid or chat_jid),
            "ZTEXT": m["text_data"] if ios_type == 0 else None, "ZSORT": 0,
        }
        target.insert("ZWAMESSAGE", values)
        target.stanzas.add((session, m["key_id"]))
        if ios_type in MEDIA_TYPES:
            media = _media_item(android, target, has, m, pk, ios_type, chat_jid, media_root, media_out, report,
                                reply_metadata=reply_meta)
            target.db.execute("UPDATE ZWAMESSAGE SET ZMEDIAITEM = ? WHERE Z_PK = ?", (media, pk))
        elif reply_meta:
            # A text message carries a quoted reply in a media item with only ZMETADATA.
            media = target.pk("WAMediaItem")
            target.insert("ZWAMEDIAITEM", MEDIA_CONSTANTS | {
                "Z_PK": media, "Z_ENT": target.ent["WAMediaItem"], "ZMESSAGE": pk, "ZMETADATA": reply_meta})
            target.db.execute("UPDATE ZWAMESSAGE SET ZMEDIAITEM = ? WHERE Z_PK = ?", (media, pk))
            report.media_rows += 1

        msg_reactions = reactions.get(m["_id"])
        if msg_reactions and target.has_message_info:
            entries = []
            for r in msg_reactions:
                sender = None if r["from_me"] else (r["sender_jid"] or (None if group else chat_jid))
                entries.append(r | {"sender_jid": sender})
            info_pk = target.pk("WAMessageInfo")
            target.insert("ZWAMESSAGEINFO", {
                "Z_PK": info_pk, "Z_ENT": target.ent["WAMessageInfo"], "Z_OPT": 1, "ZMESSAGE": pk,
                "ZRECEIPTINFO": encode_reactions(entries, phone_to_lid)})
            target.db.execute("UPDATE ZWAMESSAGE SET ZMESSAGEINFO = ? WHERE Z_PK = ?", (info_pk, pk))
            report.reactions += len(msg_reactions)
        converted[str(ios_type)] += 1
    report.converted = dict(converted)
    report.skipped = dict(skipped)


def _media_item(android: Android, target: Target, has: dict, m, message_pk: int, ios_type: int, chat_jid: str,
                media_root: Path | None, media_out: Path, report: Report,
                reply_metadata: bytes | None = None) -> int:
    pk = target.pk("WAMediaItem")
    row = android.db.execute("SELECT * FROM message_media WHERE message_row_id = ?", (m["_id"],)).fetchone() \
        if has["message_media"] else None
    values = MEDIA_CONSTANTS | {"Z_PK": pk, "Z_ENT": target.ent["WAMediaItem"], "ZMESSAGE": message_pk}
    if reply_metadata:
        values["ZMETADATA"] = reply_metadata
    if row is not None:
        # Columns come and go between WhatsApp versions: read what's there.
        col = dict(row)
        values |= {
            "ZFILESIZE": col.get("file_size") or col.get("file_length"),
            "ZMOVIEDURATION": (col.get("media_duration") or 0) if ios_type in (2, 3) else 0,
            "ZASPECTRATIO": 0.0,
            "ZTITLE": m["text_data"] or col.get("media_caption"),
            # On media rows WhatsApp keeps the MIME type and the file's SHA-256
            # (base64) in the vCard columns; Android records the same hash.
            "ZVCARDSTRING": col.get("mime_type"),
            "ZVCARDNAME": col.get("file_hash"),
        }
        if ios_type == 1 and col.get("width"):
            # WhatsApp keeps an image's size in the location columns.
            values |= {"ZLATITUDE": float(col["width"]), "ZLONGITUDE": float(col.get("height") or 0)}
        if ios_type == 8:
            values["ZTITLE"] = col.get("media_name") or values["ZTITLE"]
        values["ZMEDIALOCALPATH"] = _copy_media(col.get("file_path"), chat_jid, media_root, media_out, report)
        if values["ZMEDIALOCALPATH"] and not values["ZVCARDNAME"]:
            placed = media_out.parent / values["ZMEDIALOCALPATH"]
            values["ZVCARDNAME"] = base64.b64encode(hashlib.sha256(placed.read_bytes()).digest()).decode()
    if ios_type == 5 and has["message_location"]:
        loc = android.db.execute("SELECT latitude, longitude, place_name FROM message_location WHERE message_row_id = ?",
                                 (m["_id"],)).fetchone()
        if loc:
            values |= {"ZLATITUDE": loc["latitude"], "ZLONGITUDE": loc["longitude"], "ZTITLE": loc["place_name"]}
    if ios_type == 4 and has["message_vcard"]:
        card = android.db.execute("SELECT vcard FROM message_vcard WHERE message_row_id = ?", (m["_id"],)).fetchone()
        if card:
            values |= {"ZVCARDSTRING": card["vcard"], "ZVCARDNAME": m["text_data"]}
    target.insert("ZWAMEDIAITEM", values)
    report.media_rows += 1
    return pk


def _media_source(media_root: Path, file_path: str) -> Path:
    """Where a message_media file_path ("Media/WhatsApp Images/…") sits in a copy of the Media folder."""
    return media_root / (file_path.split("/", 1)[1] if file_path.startswith("Media/") else file_path)


def media_found(android_db: Path, media_root: Path, sample: int = 200) -> tuple[int, int]:
    """Of the newest `sample` media files the Android history names, how many this folder has."""
    try:
        with sqlite_summary.open_read_only(android_db) as db:
            paths = [r[0] for r in db.execute("SELECT file_path FROM message_media WHERE file_path IS NOT NULL "
                                              "ORDER BY message_row_id DESC LIMIT ?", (sample,))]
    except sqlite3.Error:
        return 0, 0
    return sum(_media_source(media_root, p).is_file() for p in paths), len(paths)


def _copy_media(file_path: str | None, chat_jid: str, media_root: Path | None, media_out: Path,
                report: Report) -> str | None:
    """Place one file as the iPhone keeps it; returns ZMEDIALOCALPATH, or None if it's missing."""
    if not file_path or media_root is None:
        return None
    source = _media_source(media_root, file_path)
    if not source.is_file():
        report.media_files_missing += 1
        return None
    name = str(uuid.uuid4()).upper()
    rel = Path(chat_jid) / name[0].lower() / name[1].lower() / f"{name}{source.suffix.lower()}"
    target = media_out / rel
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # A hard link costs no space; fall back to a copy across disks.
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)
    report.media_files_copied += 1
    return str(Path("Media") / rel).replace(os.sep, "/")


def _resort(target: Target, sessions: list[int]) -> None:
    """ZSORT counts up by date within each chat, old history and new rows alike."""
    for session in sessions:
        pks = [r[0] for r in target.db.execute(
            "SELECT Z_PK FROM ZWAMESSAGE WHERE ZCHATSESSION = ? ORDER BY ZMESSAGEDATE, Z_PK", (session,))]
        target.db.executemany("UPDATE ZWAMESSAGE SET ZSORT = ? WHERE Z_PK = ?", [(i, pk) for i, pk in enumerate(pks, 1)])


def _session_summaries(target: Target, sessions: list[int]) -> None:
    for session in sessions:
        last = target.db.execute(
            "SELECT Z_PK, ZMESSAGEDATE, ZTEXT FROM ZWAMESSAGE WHERE ZCHATSESSION = ? ORDER BY ZSORT DESC LIMIT 1",
            (session,)).fetchone()
        if last is None:
            continue  # a chat whose every message was of a kind not converted yet
        count = target.db.execute("SELECT count(*) FROM ZWAMESSAGE WHERE ZCHATSESSION = ?", (session,)).fetchone()[0]
        # ZSORT is 1..n; WhatsApp gives the next incoming message ZSORT =
        # ZMESSAGECOUNTER, so the counter must be at least n + 1 (native sessions
        # on a real iPhone carry counter = max(ZSORT) + 1).
        target.db.execute(
            "UPDATE ZWACHATSESSION SET ZLASTMESSAGE = ?, ZLASTMESSAGEDATE = ?, ZLASTMESSAGETEXT = ?, "
            "ZMESSAGECOUNTER = max(coalesce(ZMESSAGECOUNTER, 0), ?) WHERE Z_PK = ?",
            (last["Z_PK"], last["ZMESSAGEDATE"], last["ZTEXT"] or "", count + 1, session))


def _primary_keys(target: Target) -> None:
    """Core Data hands out the next Z_PK from Z_PRIMARYKEY.Z_MAX: keep it ahead of every row."""
    pairs = [("WAChatSession", "ZWACHATSESSION"), ("WAMessage", "ZWAMESSAGE"), ("WAMediaItem", "ZWAMEDIAITEM"),
             ("WAGroupMember", "ZWAGROUPMEMBER"), ("WAGroupInfo", "ZWAGROUPINFO")]
    if target.has_message_info:
        pairs.append(("WAMessageInfo", "ZWAMESSAGEINFO"))
    for name, table in pairs:
        target.db.execute(f"UPDATE Z_PRIMARYKEY SET Z_MAX = max(Z_MAX, (SELECT coalesce(max(Z_PK), 0) FROM {table})) "
                          "WHERE Z_NAME = ?", (name,))


def _not_converted(android: Android, report: Report | None = None) -> dict[str, int]:
    converted_replies = report.replies if report else 0
    converted_reactions = report.reactions if report else 0
    out = {}
    for label, table, done in (("quoted replies", "message_quoted", converted_replies),
                               ("reactions and other add-ons", "message_add_on", converted_reactions)):
        if android.table(table):
            left = android.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] - done
            if left > 0:
                out[label] = left
    return out


def check(db: sqlite3.Connection) -> dict[str, object]:
    """Consistency of the merged database: what WhatsApp would trip over first."""
    one = lambda sql: db.execute(sql).fetchone()[0]
    has_info = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ZWAMESSAGEINFO'").fetchone() is not None
    when_info = " WHEN 'WAMessageInfo' THEN (SELECT coalesce(max(Z_PK), 0) FROM ZWAMESSAGEINFO)" if has_info else ""
    return {
        "integrity": one("PRAGMA integrity_check"),
        "messages without a chat": one("SELECT count(*) FROM ZWAMESSAGE m LEFT JOIN ZWACHATSESSION c ON c.Z_PK = m.ZCHATSESSION WHERE c.Z_PK IS NULL"),
        "media rows not pointing back": one("SELECT count(*) FROM ZWAMESSAGE m JOIN ZWAMEDIAITEM i ON i.Z_PK = m.ZMEDIAITEM WHERE i.ZMESSAGE != m.Z_PK"),
        "group messages without a member": one(
            "SELECT count(*) FROM ZWAMESSAGE m JOIN ZWACHATSESSION c ON c.Z_PK = m.ZCHATSESSION "
            "WHERE c.ZSESSIONTYPE = 1 AND m.ZISFROMME = 0 AND m.ZGROUPMEMBER IS NULL AND m.ZMESSAGETYPE NOT IN (6, 10)"),
        "duplicate message ids in a chat": one(
            "SELECT count(*) FROM (SELECT 1 FROM ZWAMESSAGE GROUP BY ZCHATSESSION, ZSTANZAID HAVING count(*) > 1)"),
        "sort out of date order": one(
            "SELECT count(*) FROM ZWAMESSAGE a JOIN ZWAMESSAGE b ON a.ZCHATSESSION = b.ZCHATSESSION "
            "AND b.ZSORT = a.ZSORT + 1 WHERE b.ZMESSAGEDATE < a.ZMESSAGEDATE"),
        "primary keys behind rows": one(
            "SELECT count(*) FROM Z_PRIMARYKEY p WHERE p.Z_MAX < CASE p.Z_NAME "
            "WHEN 'WAMessage' THEN (SELECT max(Z_PK) FROM ZWAMESSAGE) "
            "WHEN 'WAChatSession' THEN (SELECT max(Z_PK) FROM ZWACHATSESSION) "
            "WHEN 'WAMediaItem' THEN (SELECT max(Z_PK) FROM ZWAMEDIAITEM) "
            "WHEN 'WAGroupMember' THEN (SELECT max(Z_PK) FROM ZWAGROUPMEMBER) "
            "WHEN 'WAGroupInfo' THEN (SELECT max(Z_PK) FROM ZWAGROUPINFO)" + when_info + " ELSE 0 END"),
        "messages": one("SELECT count(*) FROM ZWAMESSAGE"),
        "chats": one("SELECT count(*) FROM ZWACHATSESSION"),
        "first message": _date(one("SELECT min(ZMESSAGEDATE) FROM ZWAMESSAGE WHERE ZMESSAGEDATE > 0")),
        "last message": _date(one("SELECT max(ZMESSAGEDATE) FROM ZWAMESSAGE")),
    }


def _date(seconds) -> str | None:
    return datetime.fromtimestamp(seconds + APPLE_EPOCH, UTC).isoformat(timespec="seconds") if seconds else None


