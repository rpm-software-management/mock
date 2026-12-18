When a `.spec` file contains a `%generate_buildrequires` section following the
`%prep` section, the `unbreq` plugin would only initialize the access/modification
times of files belonging to installed `BuildRequires` providers after
`%generate_buildrequires`, because only then would the full set be known.

This would cause file accesses from steps invoked in the `%prep` section to
not be detected by the plugin.

The plugin now collects the `BuildRequires` and resets the a/m-times after every
package manager run, so the files of the statically required packages are
initialized before `%prep` and the files of dynamically required packages
right after they are installed.  The plugin remembers which files were
already handled and initializes each file only once.

The `unbreq` plugin now remembers the packages, not the file paths, whose
access/modification times were already initialized.  Files of a package that
is upgraded during the build now have their times initialized as well.

The `unbreq` plugin now initializes the access/modification times of files
on every filesystem not mounted with `noatime`, not only on `relatime` ones.
Previously, on `strictatime` mounts, all installed `BuildRequires` appeared
to be used.

The `unbreq` plugin now works correctly when multiple SRPMs are built in a
single Mock invocation.  The collected state is reset for each build and the
plugin no longer runs while the chroot for the next build is initialized.

An error in the `unbreq` plugin after a package manager run no longer hides
the original package manager error or aborts the build; the plugin is
disabled for the rest of the build instead.

The `unbreq` plugin no longer repeats its package queries after a package
manager run that changed neither the installed packages nor the set of
`BuildRequires`, which speeds up builds with the plugin enabled.
