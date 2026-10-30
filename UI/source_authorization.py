"""Fail-closed, explicit source authorization primitives."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import string
from pathlib import Path


RIGHTS_BASES = {"original", "public_domain", "licensed", "written_permission", "other_documented"}
SCOPES = {"file", "episode", "folder", "series"}


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


class SourceAuthorizations:
    def __init__(self, database: Path, input_root: Path):
        self.database = Path(database)
        root = Path(input_root)
        if root.is_symlink() or (hasattr(root, 'is_junction') and root.is_junction()):
            raise ValueError('Input root must not be a symlink or junction.')
        self.input_root = root.resolve(strict=True)
        with sqlite3.connect(self.database, factory=ClosingConnection) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS source_authorizations (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL, scope TEXT NOT NULL,
                path TEXT NOT NULL, series TEXT NOT NULL DEFAULT '', episode_paths TEXT NOT NULL DEFAULT '[]',
                rights_basis TEXT NOT NULL, reference TEXT NOT NULL, authorized_by TEXT NOT NULL,
                authorized_date TEXT NOT NULL, expires TEXT, enabled INTEGER NOT NULL DEFAULT 1,
                recursive INTEGER NOT NULL DEFAULT 0, auto_publish INTEGER NOT NULL DEFAULT 0,
                caption TEXT NOT NULL DEFAULT '', priority INTEGER NOT NULL DEFAULT 0,
                last_scanned TEXT, revoked_at TEXT
            )""")

    def canonical(self, value: str, *, directory: bool = False) -> str:
        relative = Path(value)
        if directory and value == '.':
            return '.'
        if relative.is_absolute() or not relative.parts or any(p in {'.', '..'} for p in relative.parts):
            raise ValueError('Source path must be relative to Input and contain no traversal.')
        current = self.input_root
        for part in relative.parts:
            current = current / part
            if current.is_symlink() or (hasattr(current, 'is_junction') and current.is_junction()):
                raise ValueError('Symlinks are not permitted in authorized source paths.')
        path = current.resolve(strict=True)
        if not path.is_relative_to(self.input_root) or (directory and not path.is_dir()) or (not directory and not path.is_file()):
            raise ValueError('Source must exist within Input and have the requested type.')
        return path.relative_to(self.input_root).as_posix()

    def create(self, *, name: str, scope: str, path: str, rights_basis: str,
               reference: str, authorized_by: str, authorized_date: str,
               expires: str | None = None, recursive: bool = False,
               auto_publish: bool = False, series: str = '', episode_paths: tuple[str, ...] = (),
               caption: str = '', priority: int = 0, _temporary: bool = False) -> int:
        if not all(isinstance(value, str) for value in (name, scope, path, rights_basis, reference, authorized_by, authorized_date, series, caption)):
            raise ValueError('Source fields must be text.')
        if expires is not None and not isinstance(expires, str):
            raise ValueError('Expiration must be a date.')
        if not isinstance(episode_paths, (list, tuple)) or any(not isinstance(item, str) for item in episode_paths):
            raise ValueError('Licensed episodes must be a list of paths.')
        if scope not in SCOPES or rights_basis not in RIGHTS_BASES:
            raise ValueError('Invalid scope or rights basis.')
        if not name.strip() or not reference.strip() or not authorized_by.strip():
            raise ValueError('Name, documentation reference and authorizer are required.')
        if len(reference) > 1000:
            raise ValueError('The license or permission reference must be at most 1000 characters.')
        start = dt.date.fromisoformat(authorized_date)
        end = dt.date.fromisoformat(expires) if expires else None
        if end and end < start:
            raise ValueError('Expiration must not precede authorization.')
        if type(recursive) is not bool or type(auto_publish) is not bool:
            raise ValueError('Automation and recursion must be boolean.')
        allowed = {'series','episode','title','part','total_parts','date','source'}
        if len(caption) > 2200 or any(field is not None and (field not in allowed or spec or conversion) for _,field,spec,conversion in string.Formatter().parse(caption)):
            raise ValueError('Caption contains an unsupported placeholder or is too long.')
        canonical = self.canonical(path, directory=scope in {'folder', 'series'})
        episodes = [self.canonical(item) for item in episode_paths]
        if scope == 'series' and (not series.strip() or not episodes):
            raise ValueError('Series authorizations require explicitly listed episode paths.')
        if scope == 'series' and any(not Path(item).is_relative_to(Path(canonical)) for item in episodes):
            raise ValueError('Each licensed episode must be within the selected series folder.')
        with sqlite3.connect(self.database, factory=ClosingConnection) as db:
            cursor = db.execute('''INSERT INTO source_authorizations
                (name,scope,path,series,episode_paths,rights_basis,reference,authorized_by,
                 authorized_date,expires,recursive,auto_publish,caption,priority,enabled)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (name.strip(),scope,canonical,series.strip(),json.dumps(episodes),rights_basis,
                 reference.strip(),authorized_by.strip(),str(start),str(end) if end else None,
                 int(recursive),int(auto_publish),caption,int(priority),int(not _temporary)))
            return int(cursor.lastrowid)

    def resolve(self, source_path: str, *, today: dt.date | None = None, require_auto: bool = True) -> list[int]:
        path = self.canonical(source_path)
        now = str(today or dt.date.today())
        with sqlite3.connect(self.database, factory=ClosingConnection) as db:
            rows = db.execute('''SELECT id,scope,path,episode_paths,recursive FROM source_authorizations
                WHERE enabled=1 AND (?=0 OR auto_publish=1) AND revoked_at IS NULL
                AND authorized_date<=? AND (expires IS NULL OR expires>=?) ORDER BY priority DESC,id''', (int(require_auto),now,now)).fetchall()
        matched = []
        for ident, scope, root, episodes, recursive in rows:
            if scope in {'file', 'episode'}:
                valid = path == root
            elif scope == 'series':
                valid = path in json.loads(episodes)
            else:
                target, folder = Path(path), Path(root)
                valid = target.parent == folder or (bool(recursive) and target.is_relative_to(folder))
            if valid:
                matched.append(ident)
        return matched

    def revoke(self, ident: int) -> None:
        with sqlite3.connect(self.database, factory=ClosingConnection) as db:
            cursor = db.execute("UPDATE source_authorizations SET enabled=0,auto_publish=0,revoked_at=? WHERE id=?", (dt.datetime.now(dt.timezone.utc).isoformat(),ident))
            if cursor.rowcount != 1:
                raise KeyError('Authorization not found.')

    def list(self) -> list[dict]:
        with sqlite3.connect(self.database, factory=ClosingConnection) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute('SELECT * FROM source_authorizations ORDER BY priority DESC,id')]

    def set_controls(self, ident: int, *, enabled: bool, auto_publish: bool) -> None:
        if type(enabled) is not bool or type(auto_publish) is not bool:
            raise ValueError('Source controls must be boolean.')
        with sqlite3.connect(self.database, factory=ClosingConnection) as db:
            result = db.execute('UPDATE source_authorizations SET enabled=?,auto_publish=? WHERE id=? AND revoked_at IS NULL', (int(enabled),int(auto_publish),ident))
            if result.rowcount != 1:
                raise ValueError('Source is missing or revoked; create a new authorization.')

    def update(self, ident: int, **values) -> None:
        desired_auto = values.pop('auto_publish', False)
        if type(desired_auto) is not bool:
            raise ValueError('Automatic publishing must be boolean.')
        # Validate through the same path as creation. The temporary row can
        # never authorize automatic publication, even if the process stops.
        temporary = self.create(auto_publish=False, _temporary=True, **values)
        try:
            with sqlite3.connect(self.database, factory=ClosingConnection) as db:
                db.execute('BEGIN IMMEDIATE')
                old = db.execute('SELECT revoked_at FROM source_authorizations WHERE id=?', (ident,)).fetchone()
                if not old or old[0] is not None:
                    raise ValueError('Source is missing or revoked; create a new authorization.')
                columns = ('name','scope','path','series','episode_paths','rights_basis','reference',
                           'authorized_by','authorized_date','expires','recursive','caption','priority')
                row = db.execute('SELECT '+','.join(columns)+' FROM source_authorizations WHERE id=?', (temporary,)).fetchone()
                db.execute('UPDATE source_authorizations SET '+','.join(f'{c}=?' for c in columns)+',auto_publish=? WHERE id=?', (*row,int(desired_auto),ident))
                db.execute('DELETE FROM source_authorizations WHERE id=?', (temporary,))
        finally:
            with sqlite3.connect(self.database, factory=ClosingConnection) as db:
                db.execute('DELETE FROM source_authorizations WHERE id=?', (temporary,))
