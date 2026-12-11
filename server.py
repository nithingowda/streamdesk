import base64
import gzip
import hashlib
import hmac
import html
import io
import json
import os
import re
import secrets
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

DATA = Path(os.environ.get("STREAMDESK_DATA", "/data"))
LIMIT = 48 * 1024 * 1024
SESSIONS = {}
ACTIVE = {}
LOCK = threading.Lock()
NAVIGATION = (
    ("Live TV", ("Dashboard", "Channels", "TV Guide", "DVR")),
    ("Manage", ("M3U & EPG Manager", "Stats", "Logo Manager", "Users", "Settings")),
)
SCHEMA = """
create table if not exists users(name text primary key, password text not null,
    token text not null unique, admin integer not null);
create table if not exists sources(id integer primary key, name text not null,
    url text not null, kind text not null, status text default '');
create table if not exists channels(id integer primary key, source integer references sources(id) on delete cascade,
    name text not null, group_name text not null, tvg text not null, logo text not null,
    url text not null, profile text not null default '', enabled integer not null default 1,
    backup text not null default '', catchup text not null default '', days text not null default '',
    unique(source,url));
create table if not exists guide(source integer references sources(id) on delete cascade,
    tvg text, start integer, stop integer, title text, description text,
    primary key(source,tvg,start));
create index if not exists guide_time on guide(tvg,start,stop);
create table if not exists guide_names(source integer references sources(id) on delete cascade,
    tvg text not null, name text not null, primary key(source,tvg,name));
create table if not exists logos(id integer primary key, name text, url text);
create table if not exists settings(key text primary key, value text);
create table if not exists recordings(id integer primary key autoincrement, channel integer
    references channels(id) on delete set null, title text, start integer, stop integer,
    state text default 'scheduled', file text default '');
"""


class Database(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def db():
    connection = sqlite3.connect(DATA / "streamdesk.sqlite3", timeout=15, factory=Database)
    connection.execute("pragma foreign_keys=on")
    connection.row_factory = sqlite3.Row
    return connection


def query(sql, args=()):
    with db() as conn:
        return conn.execute(sql, args).fetchall()


def setting(key, default=""):
    rows = query("select value from settings where key=?", (key,))
    return rows[0]["value"] if rows else default


def password_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 600_000)
    return salt + ":" + digest.hex()


def valid_url(value):
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or any(c in value for c in "\r\n"):
        raise ValueError("Enter an HTTP or HTTPS URL.")
    return value


def open_url(url):
    return urlopen(Request(valid_url(url), headers={"User-Agent": "Streamdesk/0.1"}), timeout=12)


def bounded(stream):
    body = stream.read(LIMIT + 1)
    if len(body) > LIMIT:
        raise ValueError("Source exceeds the 48 MiB import limit.")
    return body


def playlist(body):
    pending = None
    for line in io.TextIOWrapper(io.BytesIO(body), encoding="utf-8-sig", errors="replace"):
        line = line.strip()
        if line.startswith("#EXTINF:"):
            parts = re.split(r',(?=(?:[^"]*"[^"]*")*[^"]*$)', line, maxsplit=1)
            if len(parts) == 2:
                pending = (parts[1].strip(), dict(re.findall(r'([\w-]+)="([^"]*)"', parts[0])))
        elif pending and line and not line.startswith("#"):
            name, a = pending
            pending = None
            try:
                url = valid_url(line)
            except ValueError:
                continue
            yield (name, a.get("group-title", ""), a.get("tvg-id", ""), a.get("tvg-logo", ""),
                   url, a.get("catchup-source", ""), a.get("catchup-days", ""))


def xml_time(value):
    parts = value.split()
    return int(datetime.strptime(parts[0] + " " + (parts[1] if len(parts) > 1 else "+0000"),
                                 "%Y%m%d%H%M%S %z").timestamp())


def refresh(source):
    try:
        with open_url(source["url"]) as response:
            body = bounded(response)
        if body.startswith(b"\x1f\x8b"):
            with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
                body = bounded(stream)
        if source["kind"] in ("m3u", "xtream"):
            rows = list(playlist(body))
            if source["kind"] == "xtream":
                rows = [row for row in rows if urlsplit(row[4]).path.split("/")[-4:-3] not in (["movie"], ["series"])]
            if not rows:
                raise ValueError("No playable entries found.")
            with db() as conn:
                if not source_is_current(conn, source):
                    return
                conn.executemany("""insert into channels(source,name,group_name,tvg,logo,url,catchup,days)
                    values(?,?,?,?,?,?,?,?) on conflict(source,url) do update set
                    catchup=excluded.catchup, days=excluded.days""",
                    ((source["id"], *row) for row in rows))
        else:
            rows = []
            root = ElementTree.fromstring(body)
            if root.tag != "tv":
                raise ValueError("Expected XMLTV.")
            names = [(source["id"], channel.attrib["id"], node.text.strip())
                     for channel in root.findall("channel") if channel.get("id")
                     for node in channel.findall("display-name") if node.text and node.text.strip()]
            for item in root.findall("programme"):
                try:
                    start, stop = xml_time(item.attrib["start"]), xml_time(item.attrib["stop"])
                    if stop > start:
                        rows.append((source["id"], item.attrib["channel"], start, stop,
                                     item.findtext("title", ""), item.findtext("desc", "")))
                except (KeyError, ValueError):
                    continue
            if not rows:
                raise ValueError("No programmes found.")
            with db() as conn:
                if not source_is_current(conn, source):
                    return
                conn.execute("delete from guide where source=?", (source["id"],))
                conn.execute("delete from guide_names where source=?", (source["id"],))
                conn.executemany("insert or replace into guide values(?,?,?,?,?,?)", rows)
                conn.executemany("insert or ignore into guide_names values(?,?,?)", names)
        status = f"Imported {len(rows):,} entries"
    except Exception:
        status = "Import failed. Check the URL and source format."
    with db() as conn:
        conn.execute("update sources set status=? where id=? and url=?",
                     (status, source["id"], source["url"]))


def source_is_current(conn, source):
    conn.execute("begin immediate")
    return conn.execute("select 1 from sources where id=? and url=?",
                        (source["id"], source["url"])).fetchone() is not None


def match_epg(conn):
    def normalize(name):
        return " ".join(name.casefold().split())

    candidates = {}
    for row in conn.execute("select tvg,name from guide_names union select distinct tvg,tvg from guide"):
        candidates.setdefault(normalize(row["name"]), set()).add(row["tvg"])
    updates = []
    for row in conn.execute("select id,name from channels where tvg=''"):
        ids = candidates.get(normalize(row["name"]), set())
        if len(ids) == 1:
            updates.append((next(iter(ids)), row["id"]))
    conn.executemany("update channels set tvg=? where id=? and tvg=''", updates)
    return len(updates)


def record(job, slots):
    path = DATA / "recordings" / job["file"]
    try:
        duration = job["stop"] - int(time.time())
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-y",
             "-protocol_whitelist", "http,https,tcp,tls,crypto",
             "-rw_timeout", "12000000", "-i", valid_url(job["url"]), "-t",
             str(max(1, duration)), "-map", "0:v?", "-map", "0:a?", "-c", "copy",
             "-f", "mpegts", str(path)], timeout=max(1, duration + 15),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        state = "complete" if result.returncode == 0 and path.stat().st_size else "failed"
    except (ValueError, OSError, subprocess.TimeoutExpired):
        state = "failed"
    try:
        with db() as conn:
            conn.execute("update recordings set state=? where id=?", (state, job["id"]))
    finally:
        slots.release()


def scheduler():
    slots = threading.BoundedSemaphore(2)
    next_refresh = time.time() + 60
    while True:
        try:
            now = int(time.time())
            with db() as conn:
                conn.execute("update recordings set state='missed' where state='scheduled' and stop<=?", (now,))
                jobs = conn.execute("""select r.*, c.url from recordings r left join channels c on c.id=r.channel
                    where r.state='scheduled' and r.start<=? and r.stop>? order by r.start""", (now, now)).fetchall()
            for job in jobs:
                if not slots.acquire(blocking=False):
                    break
                filename = secrets.token_hex(16) + ".ts"
                with db() as conn:
                    updated = conn.execute("""update recordings set state='recording',file=?
                        where id=? and state='scheduled'""", (filename, job["id"])).rowcount
                if not updated:
                    slots.release()
                    continue
                threading.Thread(target=record, args=(dict(job, file=filename, url=job["url"] or ""), slots),
                                 daemon=True).start()
            interval = int(setting("refresh_minutes", "0"))
            if now >= next_refresh:
                next_refresh = now + (interval * 60 if interval else 60)
                if interval:
                    threading.Thread(target=refresh_all, daemon=True).start()
        except (sqlite3.Error, ValueError):
            pass
        time.sleep(5)


def refresh_all():
    for source in query("select * from sources"):
        refresh(source)


def esc(value):
    return html.escape(str(value if value is not None else ""), quote=True)


def stamp(epoch):
    return datetime.fromtimestamp(epoch).strftime("%d %b %H:%M")


def field(name, label, value="", kind="text", required=False):
    return (f'<label>{esc(label)}<input name="{name}" type="{kind}" value="{esc(value)}"'
            f'{" required" if required else ""}></label>')


def select(name, label, options, value=""):
    choices = "".join(f'<option value="{esc(key)}" {"selected" if key == value else ""}>{esc(title)}</option>'
                      for key, title in options)
    return f'<label>{esc(label)}<select name="{name}">{choices}</select></label>'


def table(headers, rows):
    return ('<div class="table"><table><thead><tr>' + ''.join(f'<th>{esc(h)}</th>' for h in headers)
            + '</tr></thead><tbody>' + ''.join('<tr>' + ''.join(f'<td>{v}</td>' for v in row) + '</tr>' for row in rows)
            + '</tbody></table></div>')


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # Feed and stream URLs include access tokens.
        pass

    def send(self, body, mime="text/plain; charset=utf-8", status=200, headers=()):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, url, headers=()):
        self.send("", status=303, headers=(*headers, ("Location", url)))

    def setup_request(self):
        parsed = urlsplit(self.path)
        self.route = parsed.path
        self.params = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get("streamdesk")
        except CookieError:
            cookie = None
        self.sid = cookie.value if cookie else ""
        with LOCK:
            session = SESSIONS.get(self.sid)
        if session and session[2] <= time.time():
            session = None
        self.csrf = session[1] if session else ""
        rows = query("select * from users where name=?", (session[0],)) if session else []
        self.user = rows[0] if rows else None

    def token_user(self):
        token = self.params.get("token", "")
        rows = query("select * from users where token=?", (token,)) if token else []
        return rows[0] if rows else self.user

    def page(self, title, content):
        nav = ""
        if self.user:
            for label, pages in NAVIGATION if self.admin() else NAVIGATION[:1]:
                links = "".join(
                    f'<a {"aria-current=page" if page == title else ""} '
                    f'href="/?{esc(urlencode({"page": page}))}">{esc(page)}</a>' for page in pages
                )
                nav += f'<div class="nav-group"><p>{esc(label)}</p>{links}</div>'
            nav += self.form("logout", "", "Sign out")
        error = self.params.get("message", "")
        message = f'<p role="status" class="message">{esc(error)}</p>' if error else ""
        self.send(f"""<!doctype html><html lang="en"><meta charset="utf-8">
            <meta name="viewport" content="width=device-width,initial-scale=1">
            <title>{esc(title)} · Streamdesk</title><link rel="stylesheet" href="/style.css">
            <body class="{'workspace' if self.user else 'guest'}"><aside><a class="brand" href="/">Streamdesk</a><nav>{nav}</nav></aside>
            <main><header class="page-heading"><h1>{esc(title)}</h1></header>{message}{content}</main></body></html>""", "text/html; charset=utf-8",
                  headers=(("X-Frame-Options", "DENY"),
                           ("Content-Security-Policy", "default-src 'none'; style-src 'self'; img-src http: https:; form-action 'self'; base-uri 'none'")))

    def form(self, action, fields, button, *, form_id="", **hidden):
        inputs = "".join(f'<input type="hidden" name="{key}" value="{esc(value)}">'
                         for key, value in dict(hidden, action=action, csrf=self.csrf).items())
        identifier = f' id="{esc(form_id)}"' if form_id else ""
        return f'<form method="post"{identifier}>{inputs}{fields}<button>{esc(button)}</button></form>'

    def admin(self):
        return self.user and self.user["admin"]

    def xtream_user(self):
        name, token = self.params.get("username", ""), self.params.get("password", "")
        if self.route.startswith("/live/"):
            parts = self.route.split("/")
            if len(parts) != 5:
                return None
            _, _, name, token, channel = parts
            self.route = "/live/" + channel.split(".", 1)[0]
        if not name or not token:
            return None
        rows = query("select * from users where name=? and token=?", (name, token))
        return rows[0] if rows else None

    def do_GET(self):
        try:
            self.setup_request()
            if self.route == "/health":
                return self.send("ok")
            if self.route == "/style.css":
                return self.send(Path(__file__).with_name("style.css").read_bytes(), "text/css")
            if self.route in ("/player_api.php", "/get.php", "/xmltv.php") or (
                    self.route.startswith("/live/") and self.route.count("/") == 4):
                user = self.xtream_user()
                if not user:
                    return self.send('{"user_info":{"auth":0}}', "application/json", status=401)
                if self.route == "/player_api.php":
                    return self.xtream_api(user)
                self.route = {"/get.php": "/playlist.m3u", "/xmltv.php": "/guide.xml"}.get(self.route, self.route)
                return self.feed(user)
            if self.route in ("/playlist.m3u", "/guide.xml") or (self.route.startswith("/live/") or self.route == "/segment"):
                if not self.token_user():
                    return self.send("Access denied", status=401)
                return self.feed()
            if not self.user:
                return self.page("Sign in", self.form("login", field("name", "Username", required=True)
                                 + field("password", "Password", kind="password", required=True), "Sign in"))
            if self.route == "/backup" and self.admin():
                return self.backup()
            if self.route.startswith("/recording/"):
                return self.download_recording()
            if self.route != "/":
                return self.send("Not found", status=404)
            default = "Channels" if any(key in self.params for key in ("q", "group", "offset")) else "Dashboard"
            name = self.params.get("page", default)
            pages = {"Dashboard": self.dashboard, "Channels": self.channels, "TV Guide": self.guide, "DVR": self.dvr}
            if self.admin():
                pages.update({"M3U & EPG Manager": self.manager, "Stats": self.stats, "Users": self.users,
                              "Logo Manager": self.logos, "Settings": self.settings,
                              "VOD": lambda: '<p>Planned for a future release.</p>'})
            if name not in pages:
                return self.send("Not found", status=404)
            self.page(name, pages[name]())
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (ValueError, OSError, sqlite3.Error):
            self.send("Request failed", status=400)

    def dashboard(self):
        channels = query("select count(*) n from channels where enabled=1")[0]["n"]
        scheduled = query("select count(*) n from recordings where state='scheduled'")[0]["n"]
        cards = [("Channels", "Enabled channels", channels), ("DVR", "Scheduled recordings", scheduled)]
        if self.admin():
            with LOCK:
                sessions = len(ACTIVE)
            sources = query("select name,kind,status from sources order by name limit 8")
            source_count = query("select count(*) n from sources")[0]["n"]
            cards.extend((("Stats", "Active proxy connections", sessions),
                          ("M3U & EPG Manager", "Configured sources", source_count)))
        summary = "".join(
            f'<a class="metric" href="/?{esc(urlencode({"page": page}))}">'
            f'<span>{esc(label)}</span><strong>{value:,}</strong></a>' for page, label, value in cards
        )
        body = f'<div class="metrics">{summary}</div>'
        if self.admin():
            imports = table(("Source", "Format", "Last import"),
                            ((esc(row["name"]), esc(row["kind"].upper()), esc(row["status"] or "Pending"))
                             for row in sources)) if sources else '<p>Add an M3U or XMLTV source to get started.</p>'
            body += '<section><div class="section-heading"><h2>Source imports</h2>'
            body += '<a href="/?page=M3U+%26+EPG+Manager">Manage sources</a></div>' + imports + '</section>'
        return body

    def channels(self):
        search = self.params.get("q", "")
        group = self.params.get("group", "")
        offset = max(0, int(self.params.get("offset", "0")))
        admin = bool(self.admin())
        visibility = self.params.get("visibility", "") if admin else "1"
        if visibility not in ("", "0", "1"):
            visibility = ""
        profile = self.params.get("profile", "")
        if profile not in ("", "proxy", "redirect"):
            profile = ""
        default_profile = setting("profile", "proxy")
        rows = query("""select * from channels where (?='' or enabled=cast(? as integer)) and
            (name like ? or group_name like ?) and (?='' or group_name=?) and
            (?='' or coalesce(nullif(profile,''),?)=?)
            order by group_name,name,id limit 101 offset ?""",
                     (visibility, visibility, f"%{search}%", f"%{search}%", group, group,
                      profile, default_profile, profile, offset))
        groups = query("select distinct group_name from channels where group_name<>'' and (enabled=1 or ?) order by group_name",
                       (admin,))
        group_options = [("", "All groups"), *((row["group_name"], row["group_name"]) for row in groups)]
        filters = ('<form method="get" class="filters"><input type="hidden" name="page" value="Channels">'
                   + field("q", "Search name or group", search) + select("group", "Group", group_options, group)
                   + select("profile", "Playback", [("", "All"), ("proxy", "Proxy"), ("redirect", "Redirect")], profile))
        if admin:
            filters += select("visibility", "Status", [("", "All"), ("1", "Enabled"), ("0", "Disabled")], visibility)
        filters += '<button>Search</button></form>'
        filter_params = {"page": "Channels", "q": search, "group": group, "visibility": visibility, "profile": profile}
        links = (f'<p><a href="/playlist.m3u?token={self.user["token"]}">M3U playlist</a> · '
                 f'<a href="/guide.xml?token={self.user["token"]}">XMLTV guide</a></p>'
                 f'<details><summary>Xtream Codes login</summary><p>Server <code>{esc(self.public_base())}</code><br>'
                 f'Username <code>{esc(self.user["name"])}</code><br>Password <code>{self.user["token"]}</code></p></details>')
        output = []
        logos = self.logo_choices() if admin else []
        for row in rows[:100]:
            details = f'<a href="/live/{row["id"]}">Open stream</a>' if row["enabled"] else "Disabled"
            cells = ()
            if admin:
                cells = (f'<input type="checkbox" form="bulk-channels" name="channel_ids" value="{row["id"]}" '
                         f'aria-label="Select {esc(row["name"])}">',)
                details += "<details><summary>Edit</summary>" + self.channel_form(row, logos) + self.form(
                    "delete_channel", "", "Delete", id=row["id"]) + "</details>"
            logo = f'<img src="{esc(row["logo"])}" alt="" loading="lazy">' if row["logo"] else ""
            identity = f'<span class="channel-name">{logo}<strong>{esc(row["name"])}</strong></span>'
            playback = esc((row["profile"] or default_profile).title())
            status = "Enabled" if row["enabled"] else "Disabled"
            output.append((*cells, identity, esc(row["group_name"]), esc(row["tvg"]),
                           f'<span class="pill">{playback}</span>', f'<span class="pill">{status}</span>', details))
        nav = []
        for label, target in (("Previous", offset - 100), ("Next", offset + 100)):
            if (label == "Previous" and target >= 0) or (label == "Next" and len(rows) > 100):
                nav.append(f'<a href="/?{esc(urlencode({**filter_params, "offset": target}))}">{label}</a>')
        controls = ""
        headers = ("Channel", "Group", "EPG ID", "Playback", "Status", "Actions")
        if admin:
            headers = ("Select", *headers)
            controls = ('<details><summary>Add channel</summary>' + self.channel_form({}, logos) + '</details>'
                        + self.form("match_epg", "", "Match unmapped channels to EPG")
                        + self.form("bulk_channels", select("operation", "Bulk action",
                            [("enable", "Enable"), ("disable", "Disable"), ("proxy", "Use Proxy"),
                             ("redirect", "Use Redirect"), ("default", "Use default profile"),
                             ("group", "Change group")]) + field("group_name", "New group (for Change group)"),
                            "Apply to selected channels", form_id="bulk-channels",
                            q=search, group=group, visibility=visibility, profile=profile, offset=offset))
        return ('<div class="output-links">' + links + '</div>' + filters + controls
                + (table(headers, output) if output else '<p class="empty">No channels match your filters.</p>')
                + '<div class="pagination">' + " · ".join(nav) + '</div>')

    def logo_choices(self):
        return [("", "Keep the logo URL")] + [(str(x["id"]), x["name"])
                                            for x in query("select * from logos order by name")]

    def channel_form(self, row, logos):
        row = dict(row)
        fields = "".join(field(key, label, row.get(key, ""), required=key in ("name", "url"))
                         for key, label in (("name", "Channel name"), ("group_name", "Group"), ("tvg", "XMLTV channel ID"),
                                            ("url", "Stream URL"), ("backup", "Backup stream URL"), ("logo", "Logo URL")))
        return self.form("channel", fields + select("logo_id", "Logo library", logos)
                         + select("profile", "Profile", [("", "Default"), ("proxy", "Proxy"), ("redirect", "Redirect")],
                                  row.get("profile", ""))
                         + select("enabled", "Visibility", [("1", "Enabled"), ("0", "Disabled")], str(row.get("enabled", 1))),
                         "Save channel", id=row.get("id", ""))

    def manager(self):
        rows = [(esc(row["name"]), esc(row["kind"].upper()), esc(row["status"]),
                 '<details><summary>Edit source</summary>' +
                 self.form("edit_source", field("name", "Source name", row["name"], required=True)
                           + field("url", "Source URL", row["url"], required=True), "Save and refresh", id=row["id"])
                 + "</details>" + self.form("refresh", "", "Refresh", id=row["id"]) +
                 self.form("delete_source", "", "Delete source", id=row["id"]))
                for row in query("select * from sources order by name")]
        direct = self.form("source", field("name", "Source name", required=True) + field("url", "Source URL", required=True)
                           + select("kind", "Format", [("m3u", "M3U"), ("xmltv", "XMLTV or XMLTV.gz")]), "Add source")
        xtream = self.form("xtream_source", field("name", "Provider name", required=True)
                           + field("url", "Server URL", required=True) + field("username", "Username", required=True)
                           + field("password", "Password", kind="password", required=True)
                           + select("output", "Stream format", [("ts", "MPEG-TS"), ("m3u8", "HLS")]), "Add provider")
        return ('<div class="source-actions"><details><summary>Add M3U or XMLTV</summary>' + direct + '</details>'
                + '<details><summary>Add Xtream Codes</summary>' + xtream + '</details></div>'
                + table(("Source", "Format", "Last import", "Actions"), rows))

    def guide(self):
        now = int(time.time())
        search = self.params.get("q", "")
        offset = max(0, int(self.params.get("offset", "0")))
        rows = query("""select c.id,c.name,g.start,g.stop,g.title,g.description from guide g join channels c
            on c.tvg=g.tvg where c.enabled=1 and c.tvg<>'' and g.stop>? and (c.name like ? or g.title like ?)
            group by c.id,g.start order by g.start,c.name limit 151 offset ?""", (now, f"%{search}%", f"%{search}%", offset))
        filters = '<form method="get"><input type="hidden" name="page" value="TV Guide">' + field(
            "q", "Search channels or programmes", search) + '<button>Search</button></form>'
        links = []
        for label, target in (("Previous", offset - 150), ("Next", offset + 150)):
            if (label == "Previous" and target >= 0) or (label == "Next" and len(rows) > 150):
                links.append(f'<a href="/?{esc(urlencode({"page": "TV Guide", "q": search, "offset": target}))}">{label}</a>')
        return filters + table(("Starts", "Ends", "Channel", "Programme", "DVR"),
                     ((stamp(r["start"]), stamp(r["stop"]), esc(r["name"]),
                       f'<strong>{esc(r["title"])}</strong><small>{esc(r["description"])}</small>',
                       self.form("record", "", "Record", channel=r["id"], start=r["start"], stop=r["stop"],
                                 title=r["title"]) if self.admin() else "") for r in rows[:150])) + " · ".join(links)

    def dvr(self):
        return table(("Programme", "Starts", "Ends", "Status", "Actions"),
                     ((esc(row["title"]), stamp(row["start"]), stamp(row["stop"]), esc(row["state"]),
                       (f'<a href="/recording/{row["id"]}">Download</a>' if row["state"] == "complete" else "")
                       + (self.form("cancel", "", "Cancel", id=row["id"])
                          if self.admin() and row["state"] == "scheduled" else "")
                       + (self.form("delete_recording", "", "Delete", id=row["id"])
                          if self.admin() and row["state"] != "recording" else ""))
                      for row in query("select * from recordings order by start desc")))

    def stats(self):
        with LOCK:
            sessions = [entry.copy() for entry in ACTIVE.values()]
        return f'<p>{len(sessions)} active proxy connections</p>' + table(("Channel", "User", "Started", "Bytes sent"),
                ((esc(x["channel"]), esc(x["user"]), stamp(x["start"]), f'{x["bytes"]:,}') for x in sessions))

    def users(self):
        return self.form("user", field("name", "Username", required=True)
                         + field("password", "Password", kind="password", required=True)
                         + select("role", "Role", [("viewer", "Viewer"), ("admin", "Administrator")]), "Create user") + table(
            ("Username", "Role", "Actions"),
            ((esc(row["name"]), "Administrator" if row["admin"] else "Viewer",
              self.form("rotate", "", "Rotate feed token", name=row["name"])
              + (self.form("delete_user", "", "Delete", name=row["name"]) if row["name"] != self.user["name"] else ""))
             for row in query("select * from users order by name")))

    def logos(self):
        return self.form("logo", field("name", "Logo name", required=True) + field("url", "Image URL", required=True),
                         "Add logo") + table(("Preview", "Name", "Actions"),
            ((f'<img src="{esc(x["url"])}" alt="" loading="lazy">', esc(x["name"]),
              self.form("delete_logo", "", "Delete", id=x["id"])) for x in query("select * from logos order by name")))

    def settings(self):
        return self.form("settings", select("profile", "Default stream profile", [("proxy", "Proxy"), ("redirect", "Redirect")],
                                            setting("profile", "proxy")) +
                         field("refresh_minutes", "Source refresh in minutes (0 disables)", setting("refresh_minutes", "0"), "number"),
                         "Save settings") + f"""<section><h2>Backup and restore</h2><p><a href="/backup">Download backup</a></p>
            <p>Restoring replaces the current configuration and accounts. Recordings are stored separately.</p>
            <form method="post" action="/restore?csrf={self.csrf}" enctype="multipart/form-data">
            <label>Streamdesk backup<input type="file" name="backup" accept=".json" required></label>
            <button>Restore backup</button></form></section>"""

    def do_POST(self):
        try:
            self.setup_request()
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= LIMIT:
                self.close_connection = True
                return self.send("Invalid request size", status=413)
            if self.route == "/restore":
                if not self.admin() or not hmac.compare_digest(self.params.get("csrf", ""), self.csrf):
                    self.close_connection = True
                    return self.send("Access denied", status=403)
                return self.restore(self.rfile.read(size))
            if self.route != "/" or size > 65536:
                self.close_connection = True
                return self.send("Invalid request", status=400)
            fields = parse_qs(self.rfile.read(size).decode(), keep_blank_values=True, max_num_fields=160)
            data = {k: v[0] for k, v in fields.items()}
            action = data.pop("action", "")
            if action == "login":
                return self.login(data)
            if not self.user or not hmac.compare_digest(data.pop("csrf", ""), self.csrf):
                return self.send("Access denied", status=403)
            if action == "logout":
                with LOCK:
                    SESSIONS.pop(self.sid, None)
                return self.redirect("/", (("Set-Cookie", "streamdesk=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict"),))
            if not self.admin():
                return self.send("Access denied", status=403)
            if action == "bulk_channels":
                count = self.bulk_channels(fields.get("channel_ids", []), data)
                params = {key: data.get(key, "") for key in ("q", "group", "visibility", "profile", "offset")}
                params["page"] = "Channels"
                params["message"] = f"Updated {count} channels." if count else "Select channels to update."
                return self.redirect("/?" + urlencode(params))
            if action == "match_epg":
                with db() as conn:
                    conn.execute("begin immediate")
                    count = match_epg(conn)
                return self.redirect("/?" + urlencode({"page": "Channels", "message": f"Matched {count} channels to the guide."}))
            page = self.change(action, data)
            self.redirect("/?" + urlencode({"page": page}))
        except (ValueError, KeyError, OSError, sqlite3.Error):
            self.send("Could not save the request. Check the values and try again.", status=400)

    def bulk_channels(self, selected, data):
        ids = {int(value) for value in selected}
        if not ids:
            return 0
        operations = {
            "enable": ("enabled", 1), "disable": ("enabled", 0),
            "proxy": ("profile", "proxy"), "redirect": ("profile", "redirect"),
            "default": ("profile", ""), "group": ("group_name", data.get("group_name", "").strip()),
        }
        column, value = operations[data["operation"]]
        placeholders = ",".join("?" for _ in ids)
        with db() as conn:
            return conn.execute(f"update channels set {column}=? where id in ({placeholders})",
                                (value, *ids)).rowcount

    def login(self, data):
        name, password = data.get("name", ""), data.get("password", "")
        rows = query("select * from users where name=?", (name,))
        stored = rows[0]["password"] if rows else ""
        if not 1 <= len(password) <= 256:
            return self.redirect("/?message=Invalid+credentials")
        actual = password_hash(password, stored.split(":")[0] if stored else None)
        if not rows or not hmac.compare_digest(stored, actual):
            return self.redirect("/?message=Invalid+credentials")
        sid = secrets.token_urlsafe(32)
        now = time.time()
        with LOCK:
            for key in list(SESSIONS):
                if SESSIONS[key][2] <= now:
                    SESSIONS.pop(key, None)
            SESSIONS.pop(self.sid, None)
            SESSIONS[sid] = (name, secrets.token_urlsafe(32), now + 86400)
        return self.redirect("/", (("Set-Cookie", f"streamdesk={sid}; Path=/; HttpOnly; SameSite=Strict; Max-Age=86400"),))

    def change(self, action, a):
        refresh_ids = []
        path = None
        with db() as conn:
            if action == "source":
                if a["kind"] not in ("m3u", "xmltv"):
                    raise ValueError()
                refresh_ids.append(conn.execute("insert into sources(name,url,kind) values(?,?,?)",
                                                (a["name"], valid_url(a["url"]), a["kind"])).lastrowid)
                page = "M3U & EPG Manager"
            elif action == "xtream_source":
                server = valid_url(a["url"].strip())
                parsed = urlsplit(server)
                name = a["name"].strip()
                if (not name or not a["username"] or not a["password"] or parsed.username is not None
                        or parsed.query or parsed.fragment or a["output"] not in ("ts", "m3u8")):
                    raise ValueError()
                credentials = {"username": a["username"], "password": a["password"]}
                playlist_params = urlencode({**credentials, "type": "m3u_plus", "output": a["output"]})
                base = server.rstrip("/")
                for title, url, kind in (
                    (name, f"{base}/get.php?{playlist_params}", "xtream"),
                    (f"{name} guide", f"{base}/xmltv.php?{urlencode(credentials)}", "xmltv"),
                ):
                    refresh_ids.append(conn.execute("insert into sources(name,url,kind,status) values(?,?,?,?)",
                                                    (title, url, kind, "Refresh queued")).lastrowid)
                page = "M3U & EPG Manager"
            elif action == "edit_source":
                ident = int(a["id"])
                updated = conn.execute("update sources set name=?,url=?,status=? where id=?",
                                       (a["name"], valid_url(a["url"]), "Refresh queued", ident))
                if updated.rowcount:
                    refresh_ids.append(ident)
                page = "M3U & EPG Manager"
            elif action in ("refresh", "delete_source"):
                if action == "refresh":
                    refresh_ids.append(int(a["id"]))
                else:
                    conn.execute("delete from sources where id=?", (a["id"],))
                page = "M3U & EPG Manager"
            elif action == "channel":
                if a["profile"] not in ("", "proxy", "redirect") or a["enabled"] not in ("0", "1"):
                    raise ValueError()
                logo = conn.execute("select url from logos where id=?", (a["logo_id"],)).fetchone()
                logo_url = logo["url"] if logo else a["logo"]
                values = (a["name"], a["group_name"], a["tvg"], valid_url(logo_url) if logo_url else "",
                          valid_url(a["url"]), valid_url(a["backup"]) if a["backup"] else "",
                          a["profile"], int(a["enabled"]))
                if a["id"]:
                    conn.execute("""update channels set name=?,group_name=?,tvg=?,logo=?,url=?,backup=?,
                        profile=?,enabled=? where id=?""", (*values, a["id"]))
                else:
                    conn.execute("""insert into channels(name,group_name,tvg,logo,url,backup,profile,enabled)
                        values(?,?,?,?,?,?,?,?)""", values)
                page = "Channels"
            elif action == "delete_channel":
                conn.execute("delete from channels where id=?", (a["id"],))
                page = "Channels"
            elif action == "settings":
                interval = int(a["refresh_minutes"])
                if a["profile"] not in ("proxy", "redirect") or not 0 <= interval <= 10080:
                    raise ValueError()
                conn.executemany("insert or replace into settings values(?,?)",
                                 (("profile", a["profile"]), ("refresh_minutes", str(interval))))
                page = "Settings"
            elif action == "user":
                if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", a["name"]) or not 10 <= len(a["password"]) <= 256:
                    raise ValueError()
                conn.execute("insert into users values(?,?,?,?)",
                             (a["name"], password_hash(a["password"]), secrets.token_urlsafe(32), a["role"] == "admin"))
                page = "Users"
            elif action in ("rotate", "delete_user"):
                if action == "rotate":
                    conn.execute("update users set token=? where name=?", (secrets.token_urlsafe(32), a["name"]))
                elif a["name"] != self.user["name"]:
                    conn.execute("delete from users where name=?", (a["name"],))
                    with LOCK:
                        for key in [key for key, session in SESSIONS.items() if session[0] == a["name"]]:
                            del SESSIONS[key]
                page = "Users"
            elif action in ("logo", "delete_logo"):
                if action == "logo":
                    conn.execute("insert into logos(name,url) values(?,?)", (a["name"], valid_url(a["url"])))
                else:
                    conn.execute("delete from logos where id=?", (a["id"],))
                page = "Logo Manager"
            elif action in ("record", "cancel", "delete_recording"):
                if action == "record":
                    start, stop = int(a["start"]), int(a["stop"])
                    if not 0 < stop - start <= 86400 or stop <= time.time():
                        raise ValueError()
                    conn.execute("""insert into recordings(channel,title,start,stop)
                        select ?,?,?,? where not exists (select 1 from recordings where
                        channel=? and start=? and stop=? and state in ('scheduled','recording','complete'))""",
                                 (a["channel"], a["title"], start, stop, a["channel"], start, stop))
                elif action == "cancel":
                    conn.execute("update recordings set state='cancelled' where id=? and state='scheduled'", (a["id"],))
                else:
                    row = conn.execute("delete from recordings where id=? and state!='recording' returning file",
                                       (a["id"],)).fetchone()
                    if row and row["file"]:
                        path = DATA / "recordings" / row["file"]
                page = "DVR"
            else:
                raise ValueError()
        if path:
            path.unlink(missing_ok=True)
        for source_id in refresh_ids:
            rows = query("select * from sources where id=?", (source_id,))
            if rows:
                threading.Thread(target=refresh, args=(rows[0],), daemon=True).start()
        return page

    def download_recording(self):
        ident = self.route.removeprefix("/recording/")
        rows = query("select file from recordings where id=? and state='complete'", (ident,))
        if not rows:
            return self.send("Recording unavailable", status=404)
        path = DATA / "recordings" / rows[0]["file"]
        with path.open("rb") as stream:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Content-Disposition", f'attachment; filename="recording-{int(ident)}.ts"')
            self.send_header("Content-Length", str(path.stat().st_size))
            self.end_headers()
            while chunk := stream.read(65536):
                self.wfile.write(chunk)

    CONFIG_TABLES = ("users", "sources", "channels", "guide", "logos", "settings", "guide_names")

    def backup(self):
        with db() as conn:
            conn.execute("begin")
            tables = {name: [list(row) for row in conn.execute(f"select * from {name}")]
                      for name in self.CONFIG_TABLES}
        self.send(json.dumps({"version": 1, "tables": tables}), "application/json",
                  headers=(("Content-Disposition", 'attachment; filename="streamdesk-backup.json"'),))

    def restore(self, data):
        from email.parser import BytesParser
        from email.policy import default

        content_type = self.headers.get("Content-Type", "")
        message = BytesParser(policy=default).parsebytes(
            b"Content-Type: " + content_type.encode("ascii") + b"\r\n\r\n" + data)
        part = next((part for part in message.iter_parts()
                     if part.get_param("name", header="content-disposition") == "backup"), None)
        if part is None:
            raise ValueError()
        backup = json.loads(part.get_payload(decode=True))
        if not isinstance(backup, dict) or backup.get("version") != 1 or not isinstance(backup.get("tables"), dict):
            raise ValueError()
        tables = backup["tables"]
        tables.setdefault("guide_names", [])
        with db() as conn:
            conn.execute("begin immediate")
            for name in self.CONFIG_TABLES:
                width = len(conn.execute(f"pragma table_info({name})").fetchall())
                rows = tables.get(name)
                if not isinstance(rows, list) or any(not isinstance(row, list) or len(row) != width
                                                    or any(not isinstance(v, (str, int, type(None))) for v in row)
                                                    for row in rows):
                    raise ValueError()
            if not any(row[3] == 1 for row in tables["users"]):
                raise ValueError()
            scheduled = conn.execute("""select r.id, c.id channel, c.url from recordings r join channels c
                on r.channel=c.id where r.state='scheduled'""").fetchall()
            for name in reversed(self.CONFIG_TABLES):
                conn.execute(f"delete from {name}")
            for name in self.CONFIG_TABLES:
                placeholders = ",".join("?" for _ in conn.execute(f"pragma table_info({name})"))
                conn.executemany(f"insert into {name} values({placeholders})", tables[name])
            conn.executemany("""update recordings set channel=(select id from channels where id=? and url=?)
                where id=? and state='scheduled'""", ((row["channel"], row["url"], row["id"]) for row in scheduled))
            conn.execute("update recordings set state='cancelled' where state='scheduled' and channel is null")
        with LOCK:
            SESSIONS.clear()
        self.redirect("/?message=Backup+restored.+Sign+in+with+the+restored+account.")

    def xtream_api(self, user):
        action = self.params.get("action", "")
        result = []
        if not action:
            base = urlsplit(self.public_base())
            result = {"user_info": {"username": user["name"], "password": user["token"], "auth": 1,
                                     "status": "Active", "exp_date": None, "is_trial": "0",
                                     "allowed_output_formats": ["ts", "m3u8"]},
                      "server_info": {"url": base.hostname, "port": str(base.port or 80),
                                      "https_port": str(base.port or 443), "server_protocol": base.scheme,
                                      "timezone": "UTC", "timestamp_now": int(time.time()),
                                      "time_now": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")}}
        elif action in ("get_live_categories", "get_live_streams"):
            rows = query("select * from channels where enabled=1 order by group_name,name,id")
            groups = {group: str(int(hashlib.sha256(group.encode()).hexdigest()[:7], 16) + 1)
                      for group in sorted({row["group_name"] for row in rows})}
            if action == "get_live_categories":
                result = [{"category_id": key, "category_name": name or "Uncategorized", "parent_id": 0}
                          for name, key in groups.items()]
            else:
                category = self.params.get("category_id")
                result = [{"num": i, "name": row["name"], "stream_type": "live", "stream_id": row["id"],
                           "stream_icon": row["logo"], "epg_channel_id": row["tvg"], "added": "0",
                           "category_id": groups[row["group_name"]], "custom_sid": "",
                           "tv_archive": 0, "direct_source": "", "tv_archive_duration": 0}
                          for i, row in enumerate(rows, 1)
                          if not category or category == groups[row["group_name"]]]
        elif action in ("get_short_epg", "get_simple_data_table"):
            limit = min(1000, max(1, int(self.params.get("limit", "12"))))
            rows = query("""select g.* from guide g join channels c on c.tvg=g.tvg
                where c.id=? and c.enabled=1 and g.stop>? group by g.start order by g.start limit ?""",
                (self.params.get("stream_id", ""), int(time.time()), limit))
            encode = lambda value: base64.b64encode(value.encode()).decode()
            result = {"epg_listings": [{"title": encode(row["title"]), "description": encode(row["description"]),
                       "channel_id": row["tvg"], "start_timestamp": str(row["start"]), "stop_timestamp": str(row["stop"]),
                       "start": datetime.fromtimestamp(row["start"], timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                       "end": datetime.fromtimestamp(row["stop"], timezone.utc).strftime("%Y-%m-%d %H:%M:%S")}
                      for row in rows]}
        self.send(json.dumps(result), "application/json")

    def feed(self, user=None):
        user = user or self.token_user()
        token = user["token"]
        if self.route == "/playlist.m3u":
            lines = [f'#EXTM3U x-tvg-url="{self.public_base()}/guide.xml?token={token}"']
            for row in query("select * from channels where enabled=1 order by group_name,name"):
                attr = ' '.join(f'{key}="{self.m3u_value(row[col])}"' for key, col in
                                (("tvg-id", "tvg"), ("tvg-logo", "logo"), ("group-title", "group_name")))
                if row["catchup"]:
                    attr += f' catchup="default" catchup-days="{self.m3u_value(row["days"] or "7")}"'
                    attr += f' catchup-source="{self.m3u_value(row["catchup"])}"'
                lines.extend((f'#EXTINF:-1 {attr},{self.m3u_value(row["name"])}',
                              f'{self.public_base()}/live/{row["id"]}?token={token}'))
            return self.send("\n".join(lines) + "\n", "application/x-mpegURL")
        if self.route == "/guide.xml":
            return self.xml_feed()
        if self.route == "/segment":
            url = self.params.get("url", "")
            signature = self.sign(url, token)
            if not hmac.compare_digest(self.params.get("sig", ""), signature):
                return self.send("Access denied", status=403)
            return self.relay((url,), {"name": "HLS"}, user)
        ident = self.route.removeprefix("/live/")
        rows = query("select * from channels where id=? and enabled=1", (ident,))
        if not rows:
            return self.send("Channel unavailable", status=404)
        row = rows[0]
        if (row["profile"] or setting("profile", "proxy")) == "redirect":
            return self.send("", status=302, headers=(("Location", valid_url(row["url"])),))
        return self.relay(tuple(filter(None, (row["url"], row["backup"]))), row, user)

    def public_base(self):
        configured = os.environ.get("STREAMDESK_PUBLIC_URL")
        if configured:
            return configured.rstrip("/")
        host = self.headers.get("Host", "")
        if not re.fullmatch(r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::[0-9]+)?", host):
            raise ValueError()
        return "http://" + host

    @staticmethod
    def m3u_value(value):
        return value.replace('"', "'").replace("\r", " ").replace("\n", " ")

    def xml_feed(self):
        root = ElementTree.Element("tv")
        for channel in query("select tvg,min(name) name from channels where enabled=1 and tvg<>'' group by tvg"):
            node = ElementTree.SubElement(root, "channel", id=channel["tvg"])
            ElementTree.SubElement(node, "display-name").text = channel["name"]
        for row in query("""select g.* from guide g where exists
            (select 1 from channels c where c.enabled=1 and c.tvg=g.tvg)
            group by g.tvg,g.start order by g.start"""):
            start, stop = (datetime.fromtimestamp(row[k], timezone.utc).strftime("%Y%m%d%H%M%S +0000")
                           for k in ("start", "stop"))
            node = ElementTree.SubElement(root, "programme", channel=row["tvg"], start=start, stop=stop)
            ElementTree.SubElement(node, "title").text = row["title"]
            ElementTree.SubElement(node, "desc").text = row["description"]
        self.send(ElementTree.tostring(root, encoding="utf-8", xml_declaration=True), "application/xml")

    @staticmethod
    def sign(url, token):
        return hmac.digest(SIGNING_KEY, (token + "\n" + url).encode(), "sha256").hex()

    def hls(self, content, base, token):
        def rewrite(value):
            url = valid_url(urljoin(base, value))
            return "/segment?" + urlencode({"url": url, "token": token, "sig": self.sign(url, token)})

        result = []
        for line in content.decode("utf-8-sig").splitlines():
            if line and not line.startswith("#"):
                result.append(rewrite(line.strip()))
            else:
                result.append(re.sub(r'URI="([^"]+)"', lambda match: 'URI="' + rewrite(match[1]) + '"', line))
        return "\n".join(result) + "\n"

    def relay(self, urls, row, user):
        for url in urls:
            try:
                response = open_url(url)
                content_type = response.headers.get_content_type()
                if "mpegurl" in content_type or urlsplit(response.url).path.lower().endswith(".m3u8"):
                    with response:
                        body = self.hls(bounded(response), response.url, user["token"])
                    return self.send(body, "application/vnd.apple.mpegurl")
                break
            except (OSError, ValueError):
                continue
        else:
            return self.send("Upstream unavailable", status=502)
        ident = secrets.token_hex(12)
        with LOCK:
            ACTIVE[ident] = {"channel": row["name"], "user": user["name"], "start": time.time(), "bytes": 0}
        try:
            with response:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()
                while chunk := response.read1(65536):
                    self.wfile.write(chunk)
                    with LOCK:
                        ACTIVE[ident]["bytes"] += len(chunk)
        except (OSError, ValueError):
            self.close_connection = True
        finally:
            with LOCK:
                ACTIVE.pop(ident, None)


def main():
    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "recordings").mkdir(exist_ok=True)
    with db() as conn:
        conn.execute("pragma journal_mode=wal")
        conn.executescript(SCHEMA)
        if not conn.execute("select 1 from users limit 1").fetchone():
            password = os.environ.get("STREAMDESK_ADMIN_PASSWORD", "")
            if not 10 <= len(password) <= 256:
                raise SystemExit("Set STREAMDESK_ADMIN_PASSWORD to at least 10 characters before first launch.")
            conn.execute("insert into users values(?,?,?,1)",
                         ("admin", password_hash(password), secrets.token_urlsafe(32)))
        conn.execute("update recordings set state='interrupted' where state='recording'")
    threading.Thread(target=scheduler, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", 9192), Handler)
    print("Streamdesk listening on :9192", flush=True)
    server.serve_forever()


SIGNING_KEY = secrets.token_bytes(32)

if __name__ == "__main__":
    main()
