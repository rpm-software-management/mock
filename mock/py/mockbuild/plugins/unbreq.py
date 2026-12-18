#!/usr/bin/python3

"""
A plugin which detects unused BuildRequires based on file accesses during the
RPM build.

Author: Marián Konček <mkoncek@redhat.com>
"""

# python library imports
import subprocess
import os
import re
from typing import Any, Generator, Iterable, Iterator, Optional
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

# our imports
from mockbuild.trace_decorator import getLog, traceLog
import mockbuild.util
from mockbuild.util import USE_NSPAWN
import mockbuild.mounts
import mockbuild.file_util

requires_api_version = "1.1"

class AtimeDict(dict):
    """
    A caching lazy dictionary mapping file paths to their access time.
    """
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.lock = Lock()

    def __missing__(self, key: str) -> float:
        result = os.stat(key).st_atime
        with self.lock:
            self[key] = result
        return result

@traceLog()
def init(plugins, conf, buildroot) -> None:
    """
    Plugin entry point.
    """
    Unbreq(plugins, conf, buildroot)

class Unbreq:
    """
    Mock plugin that detects unused BuildRequires in RPM builds.

    Works by tracking file access times during the build process to determine
    which packages listed as BuildRequires had their files accessed. Reports any
    BuildRequires fields whose files were not accessed as potentially
    unnecessary.
    """
    # pylint: disable=too-many-instance-attributes
    @traceLog()
    def __init__(self, plugins, conf, buildroot) -> None:
        self.buildroot = buildroot
        self.showrc_opts = conf
        self.config = buildroot.config

        self.enabled = False
        self.rpm_command: list[str] = []
        self.dnf_command: list[str] = []
        self.min_time: float = 0.0
        config_exclude_accessed_files = (
            self.config
            .get("plugin_conf", {})
            .get("unbreq_opts", {})
            .get("exclude_accessed_files", [])
        )
        if not isinstance(config_exclude_accessed_files, list):
            raise mockbuild.exception.ConfigError("unbreq plugin: expected configuration field "
                f"`exclude_accessed_files` to be a list, but was {type(config_exclude_accessed_files)}"
            )
        self.exclude_accessed_files = [re.compile(r) for r in config_exclude_accessed_files]
        self.touched_packages: set[str] = set()
        self.last_state: Optional[tuple[frozenset[str], frozenset[str]]] = None
        self.accessed_files = AtimeDict()
        self.mount_options: list[str] = []
        self.rpm_files: dict[str, list[str]] = {}
        self.buildrequires_providers: dict[str, list[str]] = {}
        self.buildrequires_deptype: dict[str, str] = {}
        self.pool: ThreadPoolExecutor = ThreadPoolExecutor(max_workers = os.process_cpu_count() or 1)

        plugins.add_hook("earlyprebuild", self._EarlyPrebuildHook)
        plugins.add_hook("postyum", self._PostYumHook)
        plugins.add_hook("postbuild", self._PostBuildHook)

    @traceLog()
    @contextmanager
    def do_with_chroot(self) -> Generator:
        """
        Provide context for execution with having the mock chroot mounted in
        the bootstrap chroot, if available.
        """
        # NOTE this should really be handled automatically by `buildroot_in_bootstrap_mounted`.
        if not USE_NSPAWN:
            with self.buildroot.shadow_utils.root.uid_manager.elevated_privileges():
                if self.buildroot.bootstrap_buildroot is not None:
                    with self.buildroot.mounts.buildroot_in_bootstrap_mounted():
                        yield
                else:
                    yield
        else:
            yield

    @traceLog()
    def check_output(self, command: list[str], *args: Any, expected_returncode = 0, **kwargs: Any) -> str:
        """
        Run `command` in the associated chroot. Raise an exception if returned code
        does not match `expected_returncode`. Additional arguments are passed to
        the function `mockbuild.util.do_with_status`.
        """
        # The `--ephemeral` flag is required in order to be able to run `systemd-nspawn` concurrently.
        kwargs["nspawn_args"] = ["--ephemeral", "--bind", self.buildroot.rootdir]
        if self.buildroot.bootstrap_buildroot is not None:
            kwargs["chrootPath"] = self.buildroot.bootstrap_buildroot.rootdir
        kwargs["returnOutput"] = True
        kwargs["raiseExc"] = False
        output, returncode = mockbuild.util.do_with_status(command, *args, **kwargs)
        if returncode != expected_returncode:
            # Copied from `mockbuild.util.do_with_status`
            raise mockbuild.exception.Error(
                f"Command failed: \n # {mockbuild.util.cmd_pretty(command)}\n{output}", returncode
            )
        return output

    @traceLog()
    def get_buildrequires(self, srpm: str) -> None:
        """
        Get the BuildRequires fields of a SRPM file and store them in `self.buildrequires_deptype`
        mapped to their dependency type.
        We recognize the following dependency types:
          * rpmlib - disregard these, we cannot use them in dnf queries
          * manual - explicitly written in the .spec file
          * auto - result of dynamic BuildRequires generation
        Dependency type strings can have more attributes separated by a comma.
        We ignore those.
        """
        output = self.check_output([*self.rpm_command, "-q", "--qf",
            "[%{REQUIREFLAGS:deptype} %{REQUIRES} %{REQUIREFLAGS:depflags} %{REQUIREVERSION}\\n]", srpm],
        )
        for line in output.splitlines():
            separator = line.find(" ")
            deptype_end = line.find(",", 0, separator)
            if deptype_end == -1:
                deptype_end = separator
            deptype = line[:deptype_end]
            buildrequires = line[separator + 1:].rstrip()
            if deptype == "rpmlib":
                continue
            self.buildrequires_deptype[buildrequires] = deptype

    @traceLog()
    def get_files(self, packages: set[str]) -> Iterator[str]:
        """
        Get the files owned by `packages` using an RPM query.
        """
        queried_packages = packages.difference(self.rpm_files.keys())
        if len(queried_packages) != 0:
            output = self.check_output([*self.rpm_command, "-q",
                "--qf", "\\n[%{FILENAMES}\\n]", *queried_packages],
            )
            package_it = iter(queried_packages)
            for line in output.splitlines():
                if not line:
                    package = next(package_it)
                    current_files: list[str] = []
                    self.rpm_files[package] = current_files
                else:
                    current_files.append(line)
        return (path for package in packages for path in self.rpm_files[package])

    @traceLog()
    def try_remove(self, packages: Iterator[str]) -> set[str]:
        """
        Try to remove `packages` and obtain all the packages (NVRs) that would
        be removed. A BuildRequires field may end up not being provided by any
        installed RPM when using `if` booleans.
        """
        result: set[str] = set()
        packages = list(packages)
        if len(packages) != 0:
            # Note that we expect this command to return 1.
            output = self.check_output([*self.dnf_command,
                "--setopt", "protected_packages=", "--assumeno", "remove", *packages],
                expected_returncode = 1,
            )
            for line in output.splitlines():
                if not line.startswith(" "):
                    continue
                nvr = line.split()
                if len(nvr) != 6:
                    continue
                result.add(f"{nvr[0]}-{nvr[2]}.{nvr[1]}")
        return result

    @traceLog()
    def get_buildrequires_providers(self, buildrequires: Iterable[str]) -> dict[str, list[str]]:
        """
        Get the mapping of BuildRequires fields to the RPMs that provide it.
        Each BR can be provided by multiple installed RPMs but we try to
        minimize it.
        """
        # Get both the mapping and the reverse mapping between each
        # BuildRequires field and the RPMs that provide it.
        br_providers: dict[str, list[str]] = {}
        provided_brs: dict[str, list[str]] = {}

        for br, output in zip(buildrequires, self.pool.map(lambda br: self.check_output(
            [*self.dnf_command, "repoquery", "--installed", "--whatprovides", br],
        ), buildrequires)):
            current_br_providers: list[str] = output.splitlines()
            br_providers[br] = current_br_providers
            for provider in current_br_providers:
                provided_brs.setdefault(provider, []).append(br)

        # We work with the assumption that the package manager installed the
        # minimal set of packages. In case we encounter a BR provided by
        # multiple RPMs, it will be because there are other BRs which are
        # provided by only one of them.
        # So sort the BR mapping by the number of providers from the shortest
        # one and if the same RPM provider is found providing a different BR,
        # remove it from the other list.

        # pylint: disable=too-many-nested-blocks,invalid-name
        sorted_br_providers = sorted(br_providers, key = lambda k: len(br_providers[k]))
        if len(sorted_br_providers) != 0 and len(br_providers[sorted_br_providers[-1]]) > 1:
            for br in sorted_br_providers:
                current_br_providers = br_providers[br]
                if len(current_br_providers) == 1:
                    for provided_br in provided_brs[current_br_providers[0]]:
                        if provided_br != br:
                            provided_brs_of_current_br_provider = br_providers[provided_br]
                            if len(provided_brs_of_current_br_provider) > 1:
                                try:
                                    provided_brs_of_current_br_provider.remove(current_br_providers[0])
                                except ValueError:
                                    pass
        return br_providers

    @traceLog()
    def check_removed_files(self, packages: Iterator[str]) -> Optional[str]:
        """
        Attempt to remove `packages` and check if any of the file owned by
        packages that would be removed, was accessed.
        """
        for path in self.get_files(self.try_remove(packages)):
            try:
                atime = self.accessed_files[self.buildroot.make_chroot_path(path)]
            except FileNotFoundError:
                continue
            if atime > self.min_time:
                for r in self.exclude_accessed_files:
                    if r.search(path) is not None:
                        break
                else:
                    return path
        return None

    @traceLog()
    def resolve_buildrequires(self) -> None:
        """
        Decide which BuildRequires fields were not used based on file accesses.
        """

        # First check each BuildRequires separately to quickly exclude most of
        # the candidates.
        brs_can_be_removed: list[tuple[str, list[str]]] = []
        for (br, providers), path in zip(self.buildrequires_providers.items(),
            self.pool.map(self.check_removed_files, (
                providers for providers in self.buildrequires_providers.values()
            ))):
            if path is not None:
                getLog().info(
                    "unbreq plugin: BuildRequires '%s' is needed because file %s was accessed",
                    br, path
                )
            elif not providers:
                getLog().info("unbreq plugin: rich dependency '%s' is not installed", br)
            else:
                brs_can_be_removed.append((br, providers))

        if len(brs_can_be_removed) == 0:
            return

        # Check if all the providers can be removed together.
        if self.check_removed_files(p for _, ps in brs_can_be_removed for p in ps) is not None:
            # Now execute the query with an increasing number of packages to be
            # certain that they all can be removed together.
            brs_it = iter(brs_can_be_removed)
            brs_can_be_removed: list[tuple[str, list[str]]] = [next(brs_it)]
            for br, providers in brs_it:
                path = self.check_removed_files((*(p for _, ps in brs_can_be_removed for p in ps), *providers))
                if path is not None:
                    getLog().info(
                        "unbreq plugin: BuildRequires '%s' is needed because file %s was accessed",
                        br, path
                    )
                else:
                    brs_can_be_removed.append((br, providers))

        for br, _ in brs_can_be_removed:
            getLog().warning("unbreq plugin: BuildRequires '%s' was not used", br)

    @traceLog()
    def set_br_files_am_time(self) -> None:
        """
        Get all the BuildRequires, the RPMs that provide them, the files they
        own and set both their access and modify timestamps to zero.
        Make sure to touch the files of each package only once.  Files are tracked
        by the package NVR so that an upgraded package gets its new files touched.
        """
        def handle_file(path: str) -> None:
            try:
                os.utime(self.buildroot.make_chroot_path(path), (0, 0))
            except FileNotFoundError:
                pass

        packages = self.try_remove(provider
            for providers in self.buildrequires_providers.values()
            for provider in providers
        ).difference(self.touched_packages)

        for _ in self.pool.map(handle_file, self.get_files(packages)):
            pass
        self.touched_packages.update(packages)

    @traceLog()
    def _EarlyPrebuildHook(self) -> None:
        """
        Initialize some chroot attributes.
        """
        if self.buildroot.pkg_manager.name == "dnf5":
            self.enabled = True
        elif self.buildroot.pkg_manager.name == "dnf4":
            self.enabled = True
            # DNF 4 can not be run concurrently
            self.pool = ThreadPoolExecutor(max_workers = 1)
        else:
            getLog().warning("unbreq plugin: '%s' package manager is not supported", self.buildroot.pkg_manager.name)

        if not self.enabled:
            return

        self.rpm_command = ["/usr/bin/rpm", "--root", self.buildroot.rootdir]
        self.dnf_command = [self.buildroot.pkg_manager.command, "--installroot", self.buildroot.rootdir]

        getLog().info("enabled unbreq plugin (earlyprebuild)")

        # The plugin instance is reused when building multiple SRPMs, but each build starts with a new chroot.
        self.touched_packages.clear()
        self.last_state = None
        self.buildrequires_deptype.clear()
        self.buildrequires_providers.clear()

        # NOTE maybe find a better example file to touch to get an atime?
        path = self.buildroot.make_chroot_path("/dev/null")
        mockbuild.file_util.touch(path)
        self.min_time = os.path.getatime(path)

        self.mount_options = mockbuild.util.do(
            ["/usr/bin/findmnt", "-n", "-o", "OPTIONS", "--target", self.buildroot.rootdir],
            returnOutput = True,
        ).rstrip().split(",")

    @traceLog()
    def collect_buildrequires_and_reset_times(self) -> None:
        """
        Collect BuildRequires from the SRPMs in the chroot, find their providers
        and reset the a/m-times of the files owned by them.
        """
        srpm_dir = self.buildroot.make_chroot_path(self.buildroot.builddir, "SRPMS")
        with self.do_with_chroot():
            for srpm in os.scandir(srpm_dir):
                self.get_buildrequires(srpm.path)
            # Skip the expensive queries if neither the BuildRequires nor the installed packages changed
            # since the previous invocation, e.g. after a package manager run that installed nothing new.
            state = (
                frozenset(self.buildrequires_deptype),
                frozenset(self.check_output([*self.rpm_command, "-qa"]).splitlines()),
            )
            if state == self.last_state:
                return
            self.buildrequires_providers = self.get_buildrequires_providers(self.buildrequires_deptype.keys())
            # Without `noatime` the access times of installed files are either not updated on access (`relatime`)
            # or equal to the installation time, which is later than `self.min_time` (`strictatime`).
            # Resetting them makes the comparison with `self.min_time` meaningful in both cases.
            if "noatime" not in self.mount_options:
                getLog().info(
                    "unbreq plugin: setting access times of files under %s to 0 (mount options: %s)",
                    self.buildroot.rootdir, ",".join(self.mount_options)
                )
                self.set_br_files_am_time()
            self.last_state = state

    @traceLog()
    def _PostYumHook(self) -> None:
        """
        This is called multiple times, but only this hook catches the potential
        temporary SRPM containing dynamically generated BuildRequires.
        We simply collect them every time this hook is invoked.
        """
        if not self.enabled:
            return

        getLog().info("enabled unbreq plugin (postyum)")

        # This hook runs in a `finally` block of the package manager execution, an exception raised here would hide
        # the original error.  Disable the plugin instead because its results would be incomplete.
        try:
            self.collect_buildrequires_and_reset_times()
        except Exception as exc:  # pylint: disable=broad-exception-caught
            getLog().warning("unbreq plugin: disabled because of an error in the postyum hook: %s", exc)
            self.enabled = False

    @traceLog()
    def _PostBuildHook(self) -> None:
        """
        Resolve accessed files to BuildRequires.
        """
        # Disable the plugin until the next build so that the postyum hook does not run while the chroot for the
        # next SRPM is being initialized.
        enabled = self.enabled
        self.enabled = False

        if not enabled or self.buildroot.state.result != "success":
            return

        getLog().info("enabled unbreq plugin (postbuild)")

        if "noatime" in self.mount_options:
            getLog().warning(
                "unbreq plugin: chroot %s is on a filesystem mounted with the 'noatime' option;"
                "detection will not work correctly,"
                "you may want to remount the proper directory with mount options 'strictatime,lazytime'",
                self.buildroot.rootdir
            )
        with self.do_with_chroot():
            self.resolve_buildrequires()
