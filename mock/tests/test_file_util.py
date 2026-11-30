# pylint: disable=redefined-outer-name
"""Providing a pytests for file_util module"""

import os
import resource
import shutil
import stat
import errno
from pathlib import Path
import subprocess
from unittest.mock import patch
import pytest

from mockbuild import file_util


@pytest.fixture
def temp_dir(tmp_path):
    """Create a temporary base directory for testing."""
    d = tmp_path / "test_rmtree_root"
    d.mkdir()
    return d


def create_dir_structure(base: Path, structure: dict):
    """Helper to create nested dir/file structure from dict."""
    for name, contents in structure.items():
        path = base / name
        if isinstance(contents, dict):  # Directory
            path.mkdir()
            create_dir_structure(path, contents)
        else:  # File
            path.write_text(contents)


def set_immutable(path: Path, immutable: bool):
    """Use chattr to set or unset immutable flag."""
    flag = "+i" if immutable else "-i"
    return subprocess.run(["chattr", flag, str(path)],
                          check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True)


def chattr_works_or_skip(path: Path):
    """sanity check of chattr actually runs or pytest.skip"""
    if not hasattr(chattr_works_or_skip, "has_chattr"):
        chattr_works_or_skip.has_chattr = shutil.which("chattr") is not None

    if not chattr_works_or_skip.has_chattr:
        pytest.skip("chattr not available on this system")

    try:
        set_immutable(path, True)
        set_immutable(path, False)
    except subprocess.CalledProcessError as e:
        pytest.skip(e.stderr.rstrip())


class TestWriteIfChanged:
    """Tests for file_util.write_if_changed"""

    def test_creates_new_file(self, temp_dir):
        """Should create the file when it does not exist."""
        path = temp_dir / "new.conf"
        file_util.write_if_changed(str(path), "new content")
        assert path.read_text() == "new content"

    def test_overwrites_when_content_differs(self, temp_dir):
        """Should overwrite the file when content changes."""
        path = temp_dir / "existing.conf"
        path.write_text("old content")
        file_util.write_if_changed(str(path), "new content")
        assert path.read_text() == "new content"

    def test_preserves_timestamp_when_unchanged(self, temp_dir):
        """Should not rewrite the file when content is identical."""
        path = temp_dir / "stable.conf"
        path.write_text("same content")
        mtime_before = path.stat().st_mtime_ns
        file_util.write_if_changed(str(path), "same content")
        mtime_after = path.stat().st_mtime_ns
        assert mtime_before == mtime_after

    def test_updates_timestamp_when_changed(self, temp_dir):
        """Should update the file timestamp when content differs."""
        path = temp_dir / "changing.conf"
        path.write_text("version 1")
        # Set mtime to the past so we can detect a change
        old_time = path.stat().st_mtime_ns - 1_000_000_000
        os.utime(str(path), ns=(old_time, old_time))
        mtime_before = path.stat().st_mtime_ns
        file_util.write_if_changed(str(path), "version 2")
        mtime_after = path.stat().st_mtime_ns
        assert mtime_after > mtime_before

    def test_handles_empty_content(self, temp_dir):
        """Should handle empty string content correctly."""
        path = temp_dir / "empty.conf"
        file_util.write_if_changed(str(path), "")
        assert path.read_text() == ""
        mtime_before = path.stat().st_mtime_ns
        file_util.write_if_changed(str(path), "")
        assert path.stat().st_mtime_ns == mtime_before

    def test_creates_new_file_with_mode(self, temp_dir):
        """Should create the file with the requested mode."""
        path = temp_dir / "private.conf"
        file_util.write_if_changed(str(path), "secret", mode=0o600)
        assert path.read_text() == "secret"
        assert path.stat().st_mode & 0o777 == 0o600

    def test_restricts_mode_when_unchanged(self, temp_dir):
        """Should set the mode of an existing file even if content is identical."""
        path = temp_dir / "private.conf"
        path.write_text("secret")
        path.chmod(0o644)
        file_util.write_if_changed(str(path), "secret", mode=0o600)
        assert path.stat().st_mode & 0o777 == 0o600

    def test_restricts_mode_when_changed(self, temp_dir):
        """Should set the mode of an existing file before writing new content."""
        path = temp_dir / "private.conf"
        path.write_text("old")
        path.chmod(0o644)
        file_util.write_if_changed(str(path), "secret", mode=0o600)
        assert path.read_text() == "secret"
        assert path.stat().st_mode & 0o777 == 0o600


class TestRmtree:
    """Integration-style tests for file_util.rmtree using real files and directories"""

    def test_rmtree_regular_directory(self, temp_dir):
        """Delete a directory with files and subdirectories."""
        struct = {
            "file1.txt": "hello",
            "subdir": {
                "file2.txt": "world",
                "nested": {}
            }
        }
        create_dir_structure(temp_dir, struct)
        os.symlink("file1.txt", str(temp_dir / "link"))

        file_util.rmtree(str(temp_dir))

        assert not temp_dir.exists()

    def test_rmtree_nonexistent_directory(self, temp_dir):
        """Should not raise if directory does not exist (ENOENT)."""
        path = temp_dir / "missing"
        # Simulate ENOENT
        with pytest.raises(FileNotFoundError):
            os.listdir(str(path))
        file_util.rmtree(str(path))  # Should not raise

    def test_rmtree_with_exclude(self, temp_dir):
        """Files in exclude list should remain."""
        struct = {
            "keep.txt": "preserve me",
            "delete.txt": "remove me",
            "subdir": {
                "keep_sub.txt": "keep",
                "del.txt": "delete"
            },
            "keepdir": {"a": "1"},
            "deletedir": {"b": "2"},
        }
        create_dir_structure(temp_dir, struct)

        exclude_paths = [
            str(temp_dir / "keep.txt"),
            str(temp_dir / "subdir" / "keep_sub.txt"),
            str(temp_dir / "keepdir"),
        ]
        file_util.rmtree(str(temp_dir), exclude=exclude_paths)

        # Excluded files should still exist
        assert (temp_dir / "keep.txt").exists()
        assert (temp_dir / "subdir" / "keep_sub.txt").exists()
        assert (temp_dir / "keepdir").exists()
        assert (temp_dir / "keepdir" / "a").exists()

        # Others should be gone
        assert not (temp_dir / "delete.txt").exists()
        assert not (temp_dir / "subdir" / "del.txt").exists()
        assert not (temp_dir / "deletedir").exists()
        assert not (temp_dir / "deletedir" / "b").exists()

    def test_rmtree_top_level_excluded(self, temp_dir):
        """If the root is excluded, nothing should happen."""
        (temp_dir / "file.txt").write_text("data")

        file_util.rmtree(str(temp_dir), exclude=(str(temp_dir),))

        # Should not be deleted
        assert temp_dir.exists()
        assert (temp_dir / "file.txt").exists()

    def test_rmtree_immutable_file_with_selinux(self, temp_dir):
        """When selinux=True, try chattr -R -i on immutable files."""
        chattr_works_or_skip(temp_dir)

        file_path = temp_dir / "locked.txt"
        file_path.write_text("I am immutable")

        # Make it immutable
        set_immutable(temp_dir, True)

        try:
            # Confirm immutability blocks deletion
            with pytest.raises(OSError):
                os.rmdir(str(temp_dir))

            # Now try rmtree with selinux=True
            file_util.rmtree(str(temp_dir), selinux=True)

            # Should succeed after chattr -i
            assert not temp_dir.exists()
        finally:
            # Cleanup: remove immutable flag if still set
            if temp_dir.exists():
                set_immutable(temp_dir, False)

    def test_rmtree_immutable_file_without_selinux(self, temp_dir):
        """Without selinux=True, immutable files should cause failure."""
        chattr_works_or_skip(temp_dir)

        file_path = temp_dir / "locked.txt"
        file_path.write_text("I am immutable")

        set_immutable(temp_dir, True)

        try:
            with pytest.raises(OSError):
                file_util.rmtree(str(temp_dir), selinux=False)
        finally:
            if temp_dir.exists():
                set_immutable(temp_dir, False)

    def test_rmtree_readonly_file(self, temp_dir):
        """Test handling of read-only files (no write permission)."""
        file_path = temp_dir / "readonly.txt"
        file_path.write_text("read only")

        # Remove write permissions
        os.chmod(str(file_path), stat.S_IREAD)

        # Should still be removable by owner
        file_util.rmtree(str(temp_dir))

        assert not temp_dir.exists()

    def test_rmtree_directory_with_readonly_dir(self, temp_dir):
        """Read-only directory should still be removable after content is gone."""
        struct = {
            "readonly_empty_dir": {},
            "readonly_dir": {
                "file.txt": "some data",
            }
        }
        create_dir_structure(temp_dir, struct)
        readonly_dir = temp_dir / "readonly_dir"
        readonly_empty_dir = temp_dir / "readonly_empty_dir"

        # Remove write permission on dirs
        os.chmod(str(readonly_empty_dir), stat.S_IREAD | stat.S_IEXEC)
        os.chmod(str(readonly_dir), stat.S_IREAD | stat.S_IEXEC)

        # 'root' could delete readonly dir
        if os.geteuid() != 0:
            with pytest.raises(OSError, match="Permission denied"):
                file_util.rmtree(str(temp_dir))
            assert (readonly_dir / "file.txt").exists()

            # Return write permission on readonly_dir
            os.chmod(str(readonly_dir), stat.S_IREAD | stat.S_IWRITE | stat.S_IEXEC)

        file_util.rmtree(str(temp_dir))

        assert not temp_dir.exists()

    def test_rmtree_symlink_itself(self, temp_dir):
        """If the path is a symlink, should raise OSError."""
        real_dir = temp_dir / "real"
        link = temp_dir / "link"
        real_dir.mkdir()
        os.symlink(real_dir, link)

        with pytest.raises(OSError, match="Cannot call rmtree on a symbolic link"):
            file_util.rmtree(str(link))

        # Real dir should still exist
        assert real_dir.exists()

    def test_rmtree_on_broken_symlink(self, temp_dir):
        """Even broken symlinks should raise."""
        link = temp_dir / "broken"
        os.symlink("/nonexistent/target", str(link))

        with pytest.raises(OSError, match="Cannot call rmtree on a symbolic link"):
            file_util.rmtree(str(link))

    def test_rmtree_error_retry_simulated(self, temp_dir):
        """Simulate delayed deletion."""
        (temp_dir / "file.txt").write_text("will be deleted late")

        # Monkey-patch os.remove to fail first few times
        original_remove = os.remove
        retries = 10 * 2 + 2

        def fake_remove(path, *, dir_fd=None):
            nonlocal retries
            if os.path.basename(path) == "file.txt" and retries:
                retries -= 1
                if retries < 12:
                    raise OSError(errno.EBUSY, "tst EBUSY", path)
                return
            original_remove(path, dir_fd=dir_fd)

        with patch("os.remove", fake_remove):
            # Patch time.sleep to avoid long waits during retry
            with patch("time.sleep"):
                with pytest.raises(OSError, match="Directory not empty"):
                    file_util.rmtree(str(temp_dir))
                with pytest.raises(OSError, match="tst EBUSY"):
                    file_util.rmtree(str(temp_dir))
                file_util.rmtree(str(temp_dir))

            assert not temp_dir.exists()

    def test_rmtree_long_path(self, temp_dir):
        """Check for directory tree deeper than PATH_MAX."""
        path_max = os.pathconf(str(temp_dir), "PC_PATH_MAX")
        if path_max < 3:
            pytest.skip(f"to short PATH_MAX: {path_max}")
        name_max = os.pathconf(str(temp_dir), "PC_NAME_MAX")
        if name_max < 1:
            pytest.skip(f"to short NAME_MAX: {name_max}")

        dir_name = "d" * name_max

        # Create a deep directory tree
        def create_dir_tree(current, min_length):
            current_fd = os.open(str(current), os.O_RDONLY)
            try:
                while len(str(current)) <= min_length:
                    current = current / dir_name
                    os.mkdir(dir_name, dir_fd=current_fd)
                    new_fd = os.open(dir_name, os.O_RDONLY, dir_fd=current_fd)
                    os.close(current_fd)
                    current_fd = new_fd
                file_fd = os.open("file.txt", os.O_WRONLY | os.O_CREAT, dir_fd=current_fd)
                with os.fdopen(file_fd, "w") as fd:
                    fd.write("data")
            finally:
                os.close(current_fd)

        try:
            create_dir_tree(temp_dir, path_max)
            file_util.rmtree(str(temp_dir))
            assert not temp_dir.exists()

            temp_dir.mkdir()
            # Not all envs support so long path
            islonglongpath = True
            try:
                create_dir_tree(temp_dir, path_max * 3)
            except OSError as e:
                if e.errno != errno.ENAMETOOLONG:
                    raise
                islonglongpath = False
            if islonglongpath:
                file_util.rmtree(str(temp_dir))
                assert not temp_dir.exists()
        finally:
            if temp_dir.exists():
                shutil.rmtree(str(temp_dir))

    def test_rmtree_many_levels(self, temp_dir):
        """Check that recursion does not hold one descriptor per level."""
        current = temp_dir
        for _ in range(600):
            current = current / "d"
            current.mkdir()

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (min(soft, 64), hard))
        except (ValueError, OSError):
            pytest.skip("cannot lower RLIMIT_NOFILE")

        try:
            file_util.rmtree(str(temp_dir))
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))

        assert not temp_dir.exists()

    def test_rmtree_symlink_out(self, temp_dir):
        """Check if symlink targets are save."""
        (temp_dir / "to rm").mkdir()

        (temp_dir / "keepdir empty").mkdir()
        (temp_dir / "keepdir").mkdir()
        (temp_dir / "file.txt").write_text("top")
        (temp_dir / "keepdir" / "file.txt").write_text("sub")

        (temp_dir / "to rm" / "link to 'empty' dir").symlink_to("../keepdir empty")
        (temp_dir / "to rm" / "link to dir").symlink_to("../keepdir")
        (temp_dir / "to rm" / "link to dir abs").symlink_to(str(temp_dir / "keepdir"))
        (temp_dir / "to rm" / "link to file").symlink_to("../file.txt")
        (temp_dir / "to rm" / "link to file abs").symlink_to(str(temp_dir / "keepdir" / "file.txt"))

        file_util.rmtree(str(temp_dir / "to rm"))

        assert not (temp_dir / "to rm").exists()

        assert (temp_dir / "file.txt").exists()
        assert (temp_dir / "keepdir empty").exists()
        assert (temp_dir / "keepdir").exists()
        assert (temp_dir / "keepdir" / "file.txt").exists()

    def test_rmtree_symlink_race(self, temp_dir):
        """A directory replaced by a symlink before opening must not be followed."""
        tree = temp_dir / "tree"
        target = temp_dir / "target"
        tree.mkdir()
        target.mkdir()
        (target / "keep.txt").write_text("keep")
        child = tree / "child"
        child.mkdir()

        original_open = os.open

        def racing_open(path, flags, mode=0o777, *, dir_fd=None):
            if path == "child":
                os.rmdir(path)
                os.symlink(target, path)
            return original_open(path, flags, mode, dir_fd=dir_fd)

        with patch("os.open", racing_open):
            with pytest.raises(OSError) as excinfo:
                file_util.rmtree(str(tree))

        assert excinfo.value.errno == errno.ENOTDIR
        assert (target / "keep.txt").exists()

    def test_rmtree_moved_ancestor(self, temp_dir):
        """Moving a directory during removal must abort instead of guessing."""
        tree = temp_dir / "tree"
        other = temp_dir / "other"
        tree.mkdir()
        other.mkdir()
        child = tree / "child"
        child.mkdir()
        moved = other / "child"

        original_listdir = os.listdir

        def moving_listdir(path="."):
            if path == "." and os.path.samefile(".", str(child)):
                os.rename(str(child), str(moved))
            return original_listdir(path)

        try:
            with patch("os.listdir", moving_listdir):
                with pytest.raises(OSError) as excinfo:
                    file_util.rmtree(str(tree))
        finally:
            shutil.rmtree(str(moved), ignore_errors=True)
            shutil.rmtree(str(tree), ignore_errors=True)

        assert excinfo.value.errno == errno.ESTALE
