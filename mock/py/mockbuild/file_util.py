# -*- coding: utf-8 -*-
# vim:expandtab:autoindent:tabstop=4:shiftwidth=4:filetype=python:textwidth=0:
import errno
import os
import os.path
import shutil
import subprocess
import time

from . import exception
from .trace_decorator import getLog, traceLog


@traceLog()
def mkdirIfAbsent(*args):
    for dirName in args:
        getLog().debug("ensuring that dir exists: %s", dirName)
        try:
            os.makedirs(dirName)
            getLog().debug("created dir: %s", dirName)
        except OSError as e:
            if e.errno != errno.EEXIST:
                getLog().exception("Could not create dir %s. Error: %s", dirName, e)
                raise exception.Error("Could not create dir %s. Error: %s" % (dirName, e))


@traceLog()
def touch(fileName):
    getLog().debug("touching file: %s", fileName)
    open(fileName, 'a').close()


def write_if_changed(filepath, content, mode=None):
    """Write content to file only if it differs from the current content,
    preserving the file timestamp when unchanged.

    When mode is set, the file is created with (and always set to) that mode,
    so that its content is never readable with broader permissions.
    """
    if mode is not None and os.path.exists(filepath):
        os.chmod(filepath, mode)
    try:
        with open(filepath, 'r', encoding="utf-8") as f:
            if f.read() == content:
                return
    except FileNotFoundError:
        pass
    if mode is None:
        with open(filepath, 'w', encoding="utf-8") as f:
            f.write(content)
        return
    fd = os.open(filepath, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, 'w', encoding="utf-8") as f:
        f.write(content)


@traceLog()
def rmtree(path, selinux=False, exclude=()):
    """Version of shutil.rmtree that ignores no-such-file-or-directory errors,
       tries harder if it finds immutable files and supports excluding paths"""
    if os.path.islink(path):
        raise OSError("Cannot call rmtree on a symbolic link: %s" % path)
    if path in exclude:
        return
    _rmtree(path, selinux, exclude)


class _RmtreeDir:
    """One directory on the removal stack."""

    __slots__ = ("path", "name", "st", "parent_st", "children")

    def __init__(self, path, name, st, parent_st):
        self.path = path
        self.name = name
        self.st = st
        self.parent_st = parent_st
        self.children = None


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW


def _chattr_immutable(path):
    """Clear immutable attributes so that removing the tree can be retried."""
    # "--" keeps a relative name such as "-bogus" from being read as an option.
    subprocess.run(["chattr", "-R", "-i", "--", path], check=False)


def _enter_dir(path, expected_st=None):
    """Enter a directory without following its final symlink.

    When expected_st is given, abort unless the opened directory is the one it
    describes; nothing is entered in that case.
    """
    fd = os.open(path, _DIR_FLAGS)
    try:
        st = os.fstat(fd)
        if expected_st is not None:
            if (st.st_dev, st.st_ino) != (expected_st.st_dev, expected_st.st_ino):
                raise OSError(errno.ESTALE,
                              f"directory moved while entering {path}")
        # Enter by descriptor; a concurrent replacement of the path cannot
        # redirect the walk elsewhere.
        os.fchdir(fd)
    finally:
        os.close(fd)
    return st


def _rmtree_remove_files(path, selinux, exclude):
    """Remove the non-directory entries of the current directory.

    Returns:
        list: (name, stat) pairs of the child directories to visit.
    """
    retries = 10
    failed_filename = None
    while True:
        try:
            dirs = []
            # Scan "." so entry names stay short even when the tree is deeper
            # than PATH_MAX.
            with os.scandir(".") as it:
                for entry in it:
                    fullname = os.path.join(path, entry.name)
                    if fullname in exclude:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        # Remember the identity so _enter_dir() can verify that
                        # the entry was not replaced before it is opened.
                        dirs.append((entry.name,
                                     entry.stat(follow_symlinks=False)))
                    else:
                        # Remove relative to the current directory; no full path
                        # is built, so long trees keep working.
                        os.remove(entry.name)
            return dirs
        except OSError as e:
            if e.errno == errno.ENOENT:
                return []
            if e.errno == errno.EBUSY:
                retries -= 1
                if retries <= 0:
                    raise
                getLog().debug("retrying failed tree remove after sleeping a bit")
                time.sleep(2)
            elif selinux and e.errno in (errno.EPERM, errno.EACCES):
                if e.filename == failed_filename:
                    raise
                failed_filename = e.filename
                # chattr needs the current directory, not a path that may exceed
                # PATH_MAX.
                _chattr_immutable(".")
            else:
                raise


def _rmtree_empty_dir(path, selinux, exclude):
    """Empty the current directory and return the child directories to visit."""
    retries = 10
    while True:
        dirs = _rmtree_remove_files(path, selinux, exclude)
        if dirs:
            return dirs
        # A file can be created between the scan and the rmdir; rescan before
        # giving up so a transient writer does not leave the tree half removed.
        remaining = os.listdir(".")
        if not remaining:
            return []
        # Entries skipped through `exclude` may be the only ones left; the final
        # rmdir accepts ENOTEMPTY in that case.
        if exclude:
            return []
        retries -= 1
        if retries <= 0:
            raise OSError(errno.ENOTEMPTY, os.strerror(errno.ENOTEMPTY), path)
        time.sleep(2)


def _rmdir(path, selinux, exclude):
    """Remove `path` relative to the current directory, with the usual retries."""
    retries = 10
    failed_filename = None
    while True:
        try:
            # The argument is relative to the current directory, so it never
            # grows past PATH_MAX while the tree is cleaned up.
            os.rmdir(path)
            return
        except OSError as e:
            if e.errno == errno.ENOENT:
                return
            if e.errno == errno.ENOTEMPTY:
                # Entries kept through `exclude` make ENOTEMPTY expected.
                if exclude:
                    return
                retries -= 1
                if retries <= 0:
                    raise
                getLog().debug("retrying failed tree remove after sleeping a bit")
                time.sleep(2)
            elif e.errno == errno.EBUSY:
                retries -= 1
                if retries <= 0:
                    raise
                getLog().debug("retrying failed tree remove after sleeping a bit")
                time.sleep(2)
            elif selinux and e.errno in (errno.EPERM, errno.EACCES):
                if e.filename == failed_filename:
                    raise
                failed_filename = e.filename
                _chattr_immutable(path)
            else:
                raise


def _rmtree(path, selinux, exclude):
    """Remove a directory tree while walking it through the process directory.

    Every directory is entered relative to its parent, so neither a descriptor per
    level nor a path longer than PATH_MAX is needed.  The identity of a directory
    is checked against the recorded one when entering it, and the identity of the
    parent is checked after climbing back with chdir(".."), so a concurrently
    renamed ancestor aborts the removal instead of making us delete entries in an
    unrelated directory.
    """
    # Keep the caller's working directory open: cleanup can remove its pathname,
    # and fchdir() still restores it through the descriptor.
    orig_cwd_fd = os.open(".", _DIR_FLAGS)
    try:
        # Resolve the name before entering the tree; realpath() applies to the
        # caller's working directory, not to the directory we are about to enter.
        root_name = os.path.basename(os.path.realpath(path))
        try:
            # Open the path as given so intermediate symlinks and ".." resolve
            # exactly as the caller expects.
            root_st = _enter_dir(path)
        except OSError as e:
            if e.errno == errno.ENOENT:
                return
            raise
        # The root is the only directory not entered through its parent, so its
        # parent identity has to be recorded here for the final climb.
        parent_st = os.stat("..")

        current = _RmtreeDir(path, None, root_st, parent_st)
        stack = []
        while True:
            if current.children is None:
                current.children = _rmtree_empty_dir(current.path, selinux,
                                                     exclude)
            if current.children:
                name, entry_st = current.children.pop()
                child_path = os.path.join(current.path, name)
                try:
                    child_st = _enter_dir(name, entry_st)
                except OSError as e:
                    if e.errno == errno.ENOENT:
                        continue
                    raise
                stack.append(current)
                current = _RmtreeDir(child_path, name, child_st, current.st)
                continue

            _enter_dir("..", current.parent_st)
            if current.name is None:
                # The root frame has no entry name in its parent; it is removed
                # below by the name resolved before the walk.
                break
            _rmdir(current.name, selinux, exclude)
            current = stack.pop()

        if root_name:
            _rmdir(root_name, selinux, exclude)
    finally:
        try:
            os.fchdir(orig_cwd_fd)
        finally:
            os.close(orig_cwd_fd)


def is_in_dir(path, directory):
    """Tests whether `path` is inside `directory`."""
    # use realpath to expand symlinks
    path = os.path.realpath(path)
    directory = os.path.realpath(directory)

    return os.path.commonprefix([path, directory]) == directory


def get_fs_type(path):
    cmd = ['/bin/stat', '-f', '-L', '-c', '%T', path]
    p = subprocess.Popen(cmd, shell=False, stdout=subprocess.PIPE,
                         universal_newlines=True)
    p.wait()
    with p.stdout as f:
        return f.readline().strip()


def find_non_nfs_dir():
    dirs = ('/dev/shm', '/run', '/tmp', '/usr/tmp', '/')
    for d in dirs:
        if not get_fs_type(d).startswith('nfs'):
            return d
    raise exception.Error('Cannot find non-NFS directory in: %s' % dirs)


def unlink_if_exists(path):
    """
    Unlink, ignore FileNotFoundError, but keep raising other exceptions.
    """
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _best_effort_removal(path, use_rmtree=True):
    try:
        os.unlink(path)
    except OSError:
        pass
    if not use_rmtree:
        return
    try:
        shutil.rmtree(path)
    except OSError:
        pass


def update_tree(dest, src):
    """
    Copy files from SRC directory into DEST, recursively.  The DEST directory
    is created, including subdirectories (if not existent).  The files in DEST
    are created or updated (shutil.copy2).  If file is about to replace
    directory or vice versa, it is done without asking.  Files that are in DEST
    and not in SRC are kept untouched.
    """

    getLog().debug("Updating files in %s with files from %s", dest, src)

    mkdirIfAbsent(dest)

    for dirpath, dirnames, filenames in os.walk(src):
        raw_subpath = os.path.relpath(dirpath, src)
        subpath = os.path.normpath(raw_subpath)
        destpath = os.path.join(dest, subpath)

        for filename in filenames:
            file_from = os.path.join(dirpath, filename)
            file_to = os.path.join(destpath, filename)
            _best_effort_removal(file_to)
            shutil.copy2(file_from, file_to)

        for subdir in dirnames:
            dest_subdir = os.path.join(destpath, subdir)
            _best_effort_removal(dest_subdir, use_rmtree=False)
            mkdirIfAbsent(dest_subdir)
