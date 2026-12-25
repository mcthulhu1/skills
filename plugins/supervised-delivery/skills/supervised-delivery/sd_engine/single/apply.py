"""Delivery mixin for applying repository changes and retaining backups."""

import hashlib
import os
import shutil
import uuid

from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import gitrepo as _m_gitrepo
from sd_engine import runtime as _m_runtime
from sd_engine import snapshots as _m_snapshots



class SingleApplyMixin:
    def retain_backup(self, path, old):
        active = self.state["active_attempt"]
        journal = active["apply_backups"].get(path)
        if journal is None:
            return
        source = os.path.join(self.source_repository, journal["source"])
        retained = os.path.join(self.state_dir, journal["retained"])
        parent_fd, source_name = _m_snapshots.open_parent(self.source_repository, source)
        try:
            temporary = source_name + ".new"
            if old is not None:
                os.makedirs(os.path.dirname(retained), mode=0o700, exist_ok=True)
                if os.path.lexists(retained):
                    if _m_snapshots.path_record(retained) != old:
                        raise _m_errors.DeliveryError(f"retained apply backup has unexpected content: {path}")
                elif _m_snapshots.path_lexists(source_name, parent_fd):
                    _m_files.rename_noreplace(source_name, retained, parent_fd, None)
                else:
                    raise _m_errors.DeliveryError(f"apply backup is missing before retention: {path}")
            if _m_snapshots.path_lexists(temporary, parent_fd):
                self.quarantine_apply_path(parent_fd, temporary, path)
            if _m_snapshots.path_lexists(source_name, parent_fd):
                self.quarantine_apply_path(parent_fd, source_name, path)
        finally:
            os.close(parent_fd)
        if old is not None:
            active["retained_backups"][path] = journal["retained"]
            record = {"checkpoint": self.state["current_checkpoint"], "attempt": active["number"],
                      "path": path, "backup": journal["retained"]}
            if record not in self.state["backup_history"]:
                self.state["backup_history"].append(record)
        active["apply_backups"].pop(path, None)

    def quarantine_apply_path(self, parent_fd, name, path):
        directory = os.path.join(self.state_dir, "apply-history")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        target = os.path.join(directory, uuid.uuid4().hex + ".rollback")
        _m_files.rename_noreplace(name, target, parent_fd, None)
        self.event("apply_rollback_quarantined", path=path, retained=_m_files.relative_path(target, self.state_dir))

    def apply_path(self, path, current, applied, original):
        ctx = {
            "path": path, "current": current, "applied": applied, "original": original,
            "active": self.state["active_attempt"],
            "source": os.path.join(self.repository, path),
            "destination": os.path.join(self.source_repository, path),
            "desired": current.get(path), "old": applied.get(path),
        }
        parent_fd, name = _m_snapshots.open_parent(self.source_repository, ctx["destination"])
        ctx["parent_fd"] = parent_fd
        ctx["name"] = name
        ctx.update({
            "journal": None, "backup_name": None, "temporary": None,
            "published_identity": None, "prepared_identity": None,
            "created_directory_identity": None, "moved_original": False,
            "original_in_backup": False, "exchange_attempted": False,
            "deletion_completed": False,
        })
        try:
            self._apply_path_check_journal(ctx)
            if original.get(path) != ctx["desired"]:
                if original.get(path) != ctx["old"] and not ctx["journal"]:
                    raise _m_errors.DeliveryError(f"original path changed concurrently; it was not overwritten: {path}")
                if ctx["desired"] is not None and ctx["desired"]["type"] == "dir":
                    self._apply_path_apply_directory(ctx)
                else:
                    self._apply_path_apply_file(ctx)
            self._apply_path_finish(ctx)
        except BaseException:
            self._apply_path_rollback(ctx)
            raise
        finally:
            os.close(parent_fd)

    def _apply_path_check_journal(self, ctx):
        path = ctx["path"]
        name = ctx["name"]
        parent_fd = ctx["parent_fd"]
        destination = ctx["destination"]
        old = ctx["old"]
        desired = ctx["desired"]
        original = ctx["original"]
        if not _m_snapshots.parent_is_current(self.source_repository, destination, parent_fd):
            raise _m_errors.DeliveryError(f"accepted parent directory moved or was replaced before apply: {path}")
        journal = ctx["active"]["apply_backups"].get(path)
        backup_name = os.path.basename(journal["source"]) if journal else None
        ctx["journal"] = journal
        ctx["backup_name"] = backup_name
        if journal:
            retained = os.path.join(self.state_dir, journal["retained"])
            if old is not None and not _m_snapshots.path_lexists(backup_name, parent_fd) and not os.path.lexists(retained) \
                    and original.get(path) != old:
                raise _m_errors.DeliveryError(f"both apply backup copies are missing: {path}")
            if not _m_snapshots.path_lexists(backup_name, parent_fd) and os.path.lexists(retained) \
                    and _m_snapshots.path_record(retained) != old:
                raise _m_errors.DeliveryError(f"retained backup differs from the expected original version: {path}")
            if _m_snapshots.path_lexists(backup_name, parent_fd) and _m_snapshots.path_record(backup_name, parent_fd) != old:
                if journal.get("exchange") and not _m_snapshots.path_lexists(name, parent_fd):
                    raise _m_errors.DeliveryError(f"owner removed an exchanged target; its backup was preserved: {path}")
                if not _m_snapshots.path_lexists(name, parent_fd):
                    _m_files.rename_noreplace(backup_name, name, parent_fd, parent_fd)
                    raise _m_errors.DeliveryError(f"newer owner content was restored from the apply backup; accepted changes were not applied: {path}")
                raise _m_errors.DeliveryError(f"apply backup differs from the expected original version: {path}")
        if journal and (original.get(path) not in (old, desired)
                        or journal.get("publication_attempted") and original.get(path) != desired
                        or journal.get("deletion_attempted") and desired is None and original.get(path) == old):
            raise _m_errors.DeliveryError(f"original target contains a newer owner version; it was not replaced: {path}")

    def _apply_path_apply_directory(self, ctx):
        path = ctx["path"]
        desired = ctx["desired"]
        active = ctx["active"]
        parent_fd = ctx["parent_fd"]
        name = ctx["name"]
        destination = ctx["destination"]
        intent = active["directory_intents"].get(path)
        if intent is None:
            intent = {"temporary": ".supervised-delivery-" + uuid.uuid4().hex + ".directory",
                      "publication_attempted": False}
            active["directory_intents"][path] = intent
            self.save()
        temporary_directory = intent["temporary"]
        if not _m_snapshots.path_lexists(temporary_directory, parent_fd):
            os.mkdir(temporary_directory, 0o700, dir_fd=parent_fd)
        directory_fd = os.open(temporary_directory, os.O_RDONLY | os.O_DIRECTORY
                               | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent_fd)
        try:
            os.fchmod(directory_fd, desired["mode"])
        finally:
            os.close(directory_fd)
        if _m_snapshots.path_record(temporary_directory, parent_fd) != desired:
            raise _m_errors.DeliveryError(f"prepared directory differs from the accepted version: {path}")
        if not _m_snapshots.parent_is_current(self.source_repository, destination, parent_fd):
            raise _m_errors.DeliveryError(f"accepted parent directory moved before directory publication: {path}")
        self.remaining_seconds()
        directory_stat = os.stat(temporary_directory, dir_fd=parent_fd, follow_symlinks=False)
        intent["publication_attempted"] = True
        self.save()
        _m_files.rename_noreplace(temporary_directory, name, parent_fd, parent_fd)
        ctx["created_directory_identity"] = (directory_stat.st_dev, directory_stat.st_ino)

    def _apply_path_apply_file(self, ctx):
        path = ctx["path"]
        desired = ctx["desired"]
        parent_fd = ctx["parent_fd"]
        name = ctx["name"]
        self._apply_file_prepare(ctx)
        journal = ctx["journal"]
        backup_name = ctx["backup_name"]
        temporary = ctx["temporary"]
        if not journal.get("exchange"):
            self._apply_file_nonexchange(ctx)
        elif _m_snapshots.path_lexists(name, parent_fd) and _m_snapshots.path_lexists(temporary, parent_fd):
            self._apply_file_exchange(ctx)
        if _m_snapshots.path_record(name, parent_fd) != desired:
            raise _m_errors.DeliveryError(f"accepted path changed during apply; concurrent content was preserved: {path}")
        ctx["original_in_backup"] = False

    def _apply_file_prepare(self, ctx):
        path = ctx["path"]
        desired = ctx["desired"]
        old = ctx["old"]
        active = ctx["active"]
        source = ctx["source"]
        parent_fd = ctx["parent_fd"]
        journal = ctx["journal"]
        if journal is None:
            backup = os.path.join(os.path.dirname(path),
                                  ".supervised-delivery-" + uuid.uuid4().hex + ".backup")
            retained = os.path.join("apply-history", uuid.uuid4().hex + ".backup")
            active["apply_backups"][path] = {"source": backup, "retained": retained, "old": old,
                                            "exchange": old is not None and desired is not None,
                                            "publication_attempted": False, "deletion_attempted": False}
            journal = active["apply_backups"][path]
            ctx["journal"] = journal
            backup_name = os.path.basename(backup)
            ctx["backup_name"] = backup_name
            self.save()
        backup_name = ctx["backup_name"]
        temporary = backup_name + ".new"
        ctx["temporary"] = temporary
        if desired is not None:
            if desired["type"] != "file":
                raise _m_errors.DeliveryError(f"only regular file changes can be applied: {path}")
            if _m_snapshots.path_lexists(temporary, parent_fd):
                self.quarantine_apply_path(parent_fd, temporary, path)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                         0o600, dir_fd=parent_fd)
            prepared_stat = os.fstat(fd)
            ctx["prepared_identity"] = (prepared_stat.st_dev, prepared_stat.st_ino)
            with os.fdopen(fd, "wb") as output, open(source, "rb") as source_file:
                shutil.copyfileobj(source_file, output)
                os.fchmod(output.fileno(), desired["mode"])
                output.flush()
                os.fsync(output.fileno())
            prepared_stat = os.stat(temporary, dir_fd=parent_fd, follow_symlinks=False)
            ctx["prepared_identity"] = (prepared_stat.st_dev, prepared_stat.st_ino)
            if _m_snapshots.path_record(temporary, parent_fd) != desired:
                raise _m_errors.DeliveryError(f"prepared file differs from the accepted version; nothing was published: {path}")

    def _apply_file_nonexchange(self, ctx):
        path = ctx["path"]
        old = ctx["old"]
        desired = ctx["desired"]
        parent_fd = ctx["parent_fd"]
        name = ctx["name"]
        destination = ctx["destination"]
        journal = ctx["journal"]
        backup_name = ctx["backup_name"]
        temporary = ctx["temporary"]
        if old is not None and not _m_snapshots.path_lexists(name, parent_fd) and not _m_snapshots.path_lexists(backup_name, parent_fd):
            raise _m_errors.DeliveryError(f"original path disappeared before its backup was created: {path}")
        if _m_snapshots.path_lexists(name, parent_fd) and _m_snapshots.path_lexists(backup_name, parent_fd):
            destination_stat = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            backup_stat = os.stat(backup_name, dir_fd=parent_fd, follow_symlinks=False)
            if (destination_stat.st_dev, destination_stat.st_ino) == (backup_stat.st_dev, backup_stat.st_ino) \
                    and _m_snapshots.path_record(name, parent_fd) == old:
                self.quarantine_apply_path(parent_fd, backup_name, path)
            else:
                raise _m_errors.DeliveryError(f"refusing to replace an existing apply backup: {path}")
        self.remaining_seconds()
        actual_original = _m_snapshots.path_record(name, parent_fd)
        if old is None and actual_original is not None and actual_original["type"] != "file":
            raise _m_errors.DeliveryError(f"concurrent non-file path was not moved into a backup: {path}")
        if _m_snapshots.path_lexists(name, parent_fd) or (old is not None and not _m_snapshots.path_lexists(backup_name, parent_fd)):
            if not _m_snapshots.parent_is_current(self.source_repository, destination, parent_fd):
                raise _m_errors.DeliveryError(f"accepted parent directory moved before backup: {path}")
            if desired is None:
                journal["deletion_target_fingerprint"] = _m_snapshots.path_fingerprint(name, parent_fd)
                journal["deletion_attempted"] = True
                self.save()
            ctx["moved_original"] = True
            ctx["original_in_backup"] = True
            _m_files.rename_noreplace(name, backup_name, parent_fd, parent_fd)
            ctx["deletion_completed"] = desired is None
            if _m_snapshots.path_record(backup_name, parent_fd) != old:
                try:
                    _m_files.rename_noreplace(backup_name, name, parent_fd, parent_fd)
                except FileExistsError:
                    pass
                raise _m_errors.DeliveryError(f"original path changed at apply time; its content was preserved: {path}")
        if desired is not None:
            if not _m_snapshots.parent_is_current(self.source_repository, destination, parent_fd):
                raise _m_errors.DeliveryError(f"accepted parent directory moved before file publication: {path}")
            self.remaining_seconds()
            journal["publication_attempted"] = True
            self.save()
            _m_files.rename_noreplace(temporary, name, parent_fd, parent_fd)
            published_stat = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            ctx["published_identity"] = (published_stat.st_dev, published_stat.st_ino)

    def _apply_file_exchange(self, ctx):
        path = ctx["path"]
        old = ctx["old"]
        desired = ctx["desired"]
        parent_fd = ctx["parent_fd"]
        name = ctx["name"]
        destination = ctx["destination"]
        journal = ctx["journal"]
        backup_name = ctx["backup_name"]
        temporary = ctx["temporary"]
        if not _m_snapshots.parent_is_current(self.source_repository, destination, parent_fd):
            raise _m_errors.DeliveryError(f"accepted parent directory moved before file exchange: {path}")
        self.remaining_seconds()
        journal["exchange_target_identity"] = _m_snapshots.path_identity(name, parent_fd)
        journal["exchange_prepared_identity"] = _m_snapshots.path_identity(temporary, parent_fd)
        journal["publication_attempted"] = True
        self.save()
        ctx["moved_original"] = True
        ctx["exchange_attempted"] = True
        _m_files.rename_exchange(name, temporary, parent_fd, parent_fd)
        published_stat = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        ctx["published_identity"] = (published_stat.st_dev, published_stat.st_ino)
        if _m_snapshots.path_record(temporary, parent_fd) != old:
            if _m_snapshots.path_record(name, parent_fd) == desired:
                self.quarantine_apply_path(parent_fd, temporary, path)
            elif not _m_snapshots.path_lexists(backup_name, parent_fd):
                _m_files.rename_noreplace(temporary, backup_name, parent_fd, parent_fd)
            raise _m_errors.DeliveryError(f"original path changed at apply time; concurrent content was preserved: {path}")
        _m_files.rename_noreplace(temporary, backup_name, parent_fd, parent_fd)

    def _apply_path_finish(self, ctx):
        path = ctx["path"]
        desired = ctx["desired"]
        applied = ctx["applied"]
        active = ctx["active"]
        parent_fd = ctx["parent_fd"]
        destination = ctx["destination"]
        if not _m_snapshots.parent_is_current(self.source_repository, destination, parent_fd):
            raise _m_errors.DeliveryError(f"accepted parent directory moved or was replaced during apply: {path}")
        intent = active["directory_intents"].get(path)
        if intent and _m_snapshots.path_lexists(intent["temporary"], parent_fd):
            if _m_snapshots.path_record(intent["temporary"], parent_fd) != desired:
                raise _m_errors.DeliveryError(f"stale prepared directory has unexpected content: {path}")
            self.quarantine_apply_path(parent_fd, intent["temporary"], path)
        if desired is None:
            applied.pop(path, None)
        else:
            applied[path] = desired
        _m_files.atomic_json(os.path.join(self.state_dir, "applied.json"), applied)
        if ctx["journal"]:
            self.retain_backup(path, ctx["old"])
        active["directory_intents"].pop(path, None)
        self.save()

    def _apply_path_rollback(self, ctx):
        path = ctx["path"]
        desired = ctx["desired"]
        old = ctx["old"]
        active = ctx["active"]
        parent_fd = ctx["parent_fd"]
        name = ctx["name"]
        destination = ctx["destination"]
        journal = ctx["journal"]
        backup_name = ctx["backup_name"]
        temporary = ctx["temporary"]
        published_identity = ctx["published_identity"]
        prepared_identity = ctx["prepared_identity"]
        created_directory_identity = ctx["created_directory_identity"]
        moved_original = ctx["moved_original"]
        original_in_backup = ctx["original_in_backup"]
        exchange_attempted = ctx["exchange_attempted"]
        deletion_completed = ctx["deletion_completed"]
        if journal and journal.get("deletion_attempted") and not deletion_completed \
                and _m_snapshots.path_record(name, parent_fd) == old \
                and journal.get("deletion_target_fingerprint") == _m_snapshots.path_fingerprint(name, parent_fd):
            journal["deletion_attempted"] = False
            journal.pop("deletion_target_fingerprint", None)
            self.save()
        if not _m_snapshots.parent_is_current(self.source_repository, destination, parent_fd):
            if published_identity is not None and _m_snapshots.path_lexists(name, parent_fd):
                current_stat = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if (current_stat.st_dev, current_stat.st_ino) == published_identity:
                    self.quarantine_apply_path(parent_fd, name, path)
            if created_directory_identity is not None and _m_snapshots.path_lexists(name, parent_fd):
                current_stat = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if (current_stat.st_dev, current_stat.st_ino) == created_directory_identity:
                    self.quarantine_apply_path(parent_fd, name, path)
            if moved_original and not _m_snapshots.path_lexists(name, parent_fd):
                if _m_snapshots.path_lexists(backup_name, parent_fd):
                    _m_files.rename_noreplace(backup_name, name, parent_fd, parent_fd)
                    if journal and journal.get("deletion_attempted") and desired is None \
                            and _m_snapshots.path_record(name, parent_fd) == old:
                        journal["deletion_attempted"] = False
                        journal.pop("deletion_target_fingerprint", None)
                        self.save()
                elif journal and journal.get("exchange") and _m_snapshots.path_lexists(temporary, parent_fd):
                    _m_files.rename_noreplace(temporary, name, parent_fd, parent_fd)
                elif journal and os.path.lexists(os.path.join(self.state_dir, journal["retained"])) \
                        and _m_snapshots.path_record(os.path.join(self.state_dir, journal["retained"])) == old:
                    os.link(os.path.join(self.state_dir, journal["retained"]), name,
                            dst_dir_fd=parent_fd, follow_symlinks=False)
        if exchange_attempted and journal and _m_snapshots.path_lexists(temporary, parent_fd):
            if _m_snapshots.path_record(temporary, parent_fd) != old and _m_snapshots.path_record(name, parent_fd) == desired:
                self.quarantine_apply_path(parent_fd, temporary, path)
            elif _m_snapshots.path_record(name, parent_fd) != old and not _m_snapshots.path_lexists(backup_name, parent_fd):
                _m_files.rename_noreplace(temporary, backup_name, parent_fd, parent_fd)
        intent = active["directory_intents"].get(path)
        if intent and _m_snapshots.path_lexists(intent["temporary"], parent_fd) \
                and not (intent.get("publication_attempted") and not _m_snapshots.path_lexists(name, parent_fd)):
            self.quarantine_apply_path(parent_fd, intent["temporary"], path)
        if prepared_identity is not None and _m_snapshots.path_lexists(temporary, parent_fd):
            prepared_stat = os.stat(temporary, dir_fd=parent_fd, follow_symlinks=False)
            if (prepared_stat.st_dev, prepared_stat.st_ino) == prepared_identity \
                    and not (journal.get("publication_attempted") and _m_snapshots.path_record(name, parent_fd) == old):
                self.quarantine_apply_path(parent_fd, temporary, path)
        if original_in_backup and not _m_snapshots.path_lexists(name, parent_fd):
            if _m_snapshots.path_lexists(backup_name, parent_fd):
                _m_files.rename_noreplace(backup_name, name, parent_fd, parent_fd)
                if journal and journal.get("deletion_attempted") and desired is None \
                        and _m_snapshots.path_record(name, parent_fd) == old:
                    journal["deletion_attempted"] = False
                    journal.pop("deletion_target_fingerprint", None)
                    self.save()
            elif journal and os.path.lexists(os.path.join(self.state_dir, journal["retained"])) \
                    and _m_snapshots.path_record(os.path.join(self.state_dir, journal["retained"])) == old:
                os.link(os.path.join(self.state_dir, journal["retained"]), name,
                        dst_dir_fd=parent_fd, follow_symlinks=False)

    def recover_apply_journal(self, applied):
        active = self.state["active_attempt"]
        for path, journal in active["apply_backups"].items():
            destination = os.path.join(self.source_repository, path)
            parent_fd, name = _m_snapshots.open_parent(self.source_repository, destination)
            try:
                backup_name = os.path.basename(journal["source"])
                temporary = backup_name + ".new"
                desired = active["accepted_records"].get(path)
                if journal.get("deletion_attempted") and desired is None \
                        and not _m_snapshots.path_lexists(backup_name, parent_fd) and _m_snapshots.path_record(name, parent_fd) == journal.get("old") \
                        and journal.get("deletion_target_fingerprint") is not None:
                    if _m_snapshots.path_fingerprint(name, parent_fd) == journal["deletion_target_fingerprint"]:
                        journal["deletion_attempted"] = False
                        journal.pop("deletion_target_fingerprint", None)
                        self.save()
                if journal.get("old") is None and journal.get("publication_attempted") \
                        and not _m_snapshots.path_lexists(name, parent_fd):
                    if _m_snapshots.path_lexists(temporary, parent_fd):
                        journal["publication_attempted"] = False
                        self.save()
                    else:
                        raise _m_errors.DeliveryError(f"published new file is missing after interruption; owner deletion is preserved: {path}")
                exchange_confirmed = _m_snapshots.path_identity(name, parent_fd) == journal.get("exchange_prepared_identity") is not None \
                    and _m_snapshots.path_identity(temporary, parent_fd) == journal.get("exchange_target_identity") is not None
                if journal.get("exchange") and journal.get("publication_attempted") and not exchange_confirmed \
                        and _m_snapshots.path_record(name, parent_fd) == journal.get("old") and _m_snapshots.path_record(temporary, parent_fd) == desired:
                    journal["publication_attempted"] = False
                    self.save()
                if _m_snapshots.path_lexists(temporary, parent_fd):
                    if journal.get("exchange") and exchange_confirmed \
                            and _m_snapshots.path_record(temporary, parent_fd) != journal.get("old"):
                        self.quarantine_apply_path(parent_fd, temporary, path)
                        raise _m_errors.DeliveryError(f"owner content changed after exchange; both versions are preserved, "
                                            f"and the current target was not replaced: {path}")
                    elif journal.get("exchange") and not _m_snapshots.path_lexists(backup_name, parent_fd) \
                            and (not _m_snapshots.path_lexists(name, parent_fd) or _m_snapshots.path_record(name, parent_fd) == desired):
                        _m_files.rename_noreplace(temporary, backup_name, parent_fd, parent_fd)
                    else:
                        self.quarantine_apply_path(parent_fd, temporary, path)
                retained = os.path.join(self.state_dir, journal["retained"])
                if not _m_snapshots.path_lexists(backup_name, parent_fd) and os.path.lexists(retained):
                    continue
                if applied.get(path) != desired and not _m_snapshots.path_lexists(name, parent_fd):
                    if not _m_snapshots.path_lexists(backup_name, parent_fd):
                        continue
                    backup_record = _m_snapshots.path_record(backup_name, parent_fd)
                    if journal.get("exchange") or (desired is None and backup_record == journal.get("old")):
                        continue
                    _m_files.rename_noreplace(backup_name, name, parent_fd, parent_fd)
                    if backup_record != journal.get("old"):
                        raise _m_errors.DeliveryError(f"newer owner content was restored from the apply backup; "
                                            f"accepted changes were not applied: {path}")
            finally:
                os.close(parent_fd)
        for path, intent in active["directory_intents"].items():
            destination = os.path.join(self.source_repository, path)
            parent_fd, name = _m_snapshots.open_parent(self.source_repository, destination)
            try:
                if intent.get("publication_attempted") and not _m_snapshots.path_lexists(name, parent_fd):
                    if _m_snapshots.path_lexists(intent["temporary"], parent_fd):
                        intent["publication_attempted"] = False
                        self.save()
                    else:
                        raise _m_errors.DeliveryError(f"published new directory is missing after interruption; "
                                            f"owner deletion is preserved: {path}")
                elif _m_snapshots.path_lexists(intent["temporary"], parent_fd):
                    self.quarantine_apply_path(parent_fd, intent["temporary"], path)
            finally:
                os.close(parent_fd)

    def apply_accepted(self, evidence_hash):
        self.guard_secret_files("apply")
        active = self.state["active_attempt"]
        active.setdefault("apply_backups", {})
        active.setdefault("retained_backups", {})
        active.setdefault("directory_intents", {})
        applied = _m_files.load_json(os.path.join(self.state_dir, "applied.json"))
        self.recover_apply_journal(applied)
        current = self.snapshot_for(self.repository)
        current_hash = hashlib.sha256(_m_runtime.json_text(current).encode("utf-8")).hexdigest()
        if current_hash != evidence_hash:
            raise _m_errors.DeliveryError("accepted workspace changed after evidence verification; nothing was applied")
        self.remaining_seconds()
        _m_snapshots.enforce_allowed(self.repository, self.baseline, self.contract["allowed_writes"], snapshot=self.snapshot_for)
        self.guard_git()
        saved = _m_files.load_json(os.path.join(self.state_dir, "preflight.json"))
        expected_git = {key: saved[key] for key in _m_gitrepo.GIT_STATE_KEYS}
        if _m_gitrepo.git_state(self.source_repository) != expected_git:
            raise _m_errors.DeliveryError("original repository Git state changed before accepted changes could be applied")
        for path, journal in list(active["apply_backups"].items()):
            desired = current.get(path)
            destination = os.path.join(self.source_repository, path)
            if applied.get(path) == desired and _m_snapshots.path_record(destination) == desired:
                self.retain_backup(path, journal.get("old"))
            elif applied.get(path) == desired:
                raise _m_errors.DeliveryError(f"journaled path no longer matches its accepted version: {path}")
            elif journal.get("old") is None and journal.get("publication_attempted") \
                    and _m_snapshots.path_record(destination) == desired:
                applied[path] = desired
                _m_files.atomic_json(os.path.join(self.state_dir, "applied.json"), applied)
                self.retain_backup(path, None)
            elif not os.path.lexists(os.path.join(self.source_repository, journal["source"])) \
                    and os.path.lexists(os.path.join(self.state_dir, journal["retained"])):
                if _m_snapshots.path_record(destination) != desired:
                    raise _m_errors.DeliveryError(f"owner changed a retained journaled path after publication: {path}")
                if desired is None:
                    applied.pop(path, None)
                else:
                    applied[path] = desired
                _m_files.atomic_json(os.path.join(self.state_dir, "applied.json"), applied)
                self.retain_backup(path, journal.get("old"))
        self.save()
        paths = _m_snapshots.changed_paths(applied, current)
        for path in paths:
            old = applied.get(path)
            desired = current.get(path)
            if desired is not None and desired["type"] not in ("file", "dir"):
                raise _m_errors.DeliveryError(f"only regular files and new directories can be applied: {path}")
            if desired is not None and desired["type"] == "dir" and old is not None:
                raise _m_errors.DeliveryError(f"replacement by a directory is not supported: {path}")
            if old is not None and old["type"] == "dir":
                raise _m_errors.DeliveryError(f"deleting or replacing an existing directory is not supported: {path}")
        raw_original = self.snapshot_for(self.source_repository)
        for journal in active["apply_backups"].values():
            raw_original.pop(journal["source"], None)
            raw_original.pop(journal["source"] + ".new", None)
        for path, intent in active["directory_intents"].items():
            raw_original.pop(os.path.join(os.path.dirname(path), intent["temporary"]), None)
        for path in paths:
            if path not in active["apply_backups"] \
                    and raw_original.get(path) not in (applied.get(path), current.get(path)):
                raise _m_errors.DeliveryError(f"original target changed before apply; nothing was written for it: {path}")
        for path in paths:
            raw_original = self.snapshot_for(self.source_repository)
            original = dict(raw_original)
            for journal in active["apply_backups"].values():
                original.pop(journal["source"], None)
                original.pop(journal["source"] + ".new", None)
            for intent_path, intent in active["directory_intents"].items():
                original.pop(os.path.join(os.path.dirname(intent_path), intent["temporary"]), None)
            for other in set(original) | set(applied) | set(current):
                if other not in paths and original.get(other) != applied.get(other):
                    raise _m_errors.DeliveryError(f"original worktree changed during the run: {other}")
            self.remaining_seconds()
            self.guard_secret_files("apply")
            self.apply_path(path, current, applied, original)
        if active["apply_backups"]:
            raise _m_errors.DeliveryError("apply journal still contains backups")
        self.guard_secret_files("apply")
        if self.snapshot_for(self.source_repository) != current:
            raise _m_errors.DeliveryError("applied worktree does not match the accepted isolated snapshot")
        if _m_gitrepo.git_state(self.source_repository) != expected_git:
            raise _m_errors.DeliveryError("original repository Git state changed during apply; inspect the applied paths and owner changes")
        self.remaining_seconds()
        self.event("accepted_changes_applied", checkpoint=self.state["current_checkpoint"])
