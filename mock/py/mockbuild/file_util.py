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
    _recursive_rmtree(path, selinux, exclude)


def _recursive_rmtree(path, selinux, exclude):  # pylint: disable=too-many-statements
    """Recursively remove a directory tree, with support for retries and SELinux-related issues.

    This function attempts to remove a directory and all its contents, handling common
    filesystem errors gracefully. It supports retry mechanisms for transient errors,
    exclusion of specific paths from deletion, and special handling for SELinux attributes.

    If removal fails due to permission, access, or busy device errors, the function may
    retry up to 10 times with a 2-second delay between attempts. For SELinux-related
    permission issues, it attempts to remove immutable attributes using `chattr`.

    Entries are removed relative to directory file descriptors, so a tree deeper than
    PATH_MAX can be removed as well.  SELinux immutable-file recovery still runs
    `chattr` with a full path.

    Args:
        path (str): The root path of the directory tree to remove. Must be a valid directory.
        selinux (bool): If True, enables special handling for SELinux-related permission issues
            by attempting to remove immutable attributes via `chattr -R -i`.
        exclude (set or list): A collection of file or directory paths (as strings) to exclude
            from deletion. Matching is exact using full path comparison."""
    _rmtree_at(path, None, None, selinux, exclude)


def _open_dir(path, parent_fd, name):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
    if parent_fd is None:
        return os.open(path, flags)
    return os.open(name, flags, dir_fd=parent_fd)


def _scandir_argument(dir_fd):
    # os.scandir() accepts a file descriptor only since Python 3.7.
    if os.scandir in os.supports_fd:
        return dir_fd
    return f"/proc/self/fd/{dir_fd}"


def _rmtree_at(path, parent_fd, name, selinux, exclude):
    # pylint: disable=too-many-branches,too-many-locals,too-many-statements
    """Remove the directory at `path`, which is `name` relative to `parent_fd`."""
    try_again = True
    retries = 10
    failed_to_handle = False
    failed_filename = None
    while try_again:
        try_again = False
        try:
            dir_fd = _open_dir(path, parent_fd, name)
            try:
                # To avoid holding directory FDs during recursive traversal, we will
                # defer processing directories until after the current directory is closed
                dirs = []
                with os.scandir(_scandir_argument(dir_fd)) as it:
                    for entry in it:
                        fullname = os.path.join(path, entry.name)
                        if fullname not in exclude:
                            if entry.is_dir(follow_symlinks=False):
                                dirs.append(entry.name)
                            else:
                                os.remove(entry.name, dir_fd=dir_fd)
            finally:
                os.close(dir_fd)
            for child in dirs:
                child_path = os.path.join(path, child)
                try:
                    try:
                        _rmtree_at(child_path, None, None, selinux, exclude)
                    except OSError as e:
                        if e.errno != errno.ENAMETOOLONG:
                            raise
                        child_fd = _open_dir(path, parent_fd, name)
                        try:
                            _rmtree_at(child_path, child_fd, child, selinux, exclude)
                        finally:
                            os.close(child_fd)
                except OSError as e:
                    if e.errno in (errno.EPERM, errno.EACCES, errno.EBUSY):
                        # we already tried handling this on lower level and failed,
                        # there's no point in trying again now
                        failed_to_handle = True
                    raise
            if parent_fd is None:
                os.rmdir(path)
            else:
                os.rmdir(name, dir_fd=parent_fd)
        except OSError as e:
            if failed_to_handle:
                raise
            if e.errno == errno.ENOENT:  # no such file or directory
                pass
            elif e.errno == errno.ENOTEMPTY:  # there's something left
                if exclude:  # but it is excluded
                    pass
                else:  # likely during Ctrl+C something additional data
                    try_again = True
                    retries -= 1
                    if retries <= 0:
                        raise
                    time.sleep(2)
            elif selinux and (e.errno == errno.EPERM or e.errno == errno.EACCES):
                try_again = True
                if failed_filename == e.filename:
                    raise
                failed_filename = e.filename
                os.system("chattr -R -i %s" % path)
            elif e.errno == errno.EBUSY:
                retries -= 1
                if retries <= 0:
                    raise
                try_again = True
                getLog().debug("retrying failed tree remove after sleeping a bit")
                time.sleep(2)
            else:
                raise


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
