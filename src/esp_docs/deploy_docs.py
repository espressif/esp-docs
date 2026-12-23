#!/usr/bin/env python3
#
# CI script to deploy docs to a webserver. Not useful outside of CI environment
#
#
# Copyright 2020 Espressif Systems (Shanghai) PTE LTD
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
import functools
import glob
import hashlib
import os
import os.path
import posixpath
import re
import stat
import subprocess
import tarfile

from .util.util import is_stable_version

_HASH_CHUNK_SIZE = 1024 * 1024


def _sha256_file(path):
    """Compute the SHA-256 digest of a file in chunks."""
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(_HASH_CHUNK_SIZE), b''):
            digest.update(chunk)
    return digest.digest()


class _HardlinkDeduplicator:
    """Map identical regular files to their first archive member."""

    def __init__(self):
        # (size, mode, sha256_digest) -> canonical_arcname
        self._by_hash = {}
        self.deduplicated_files = 0
        self.saved_bytes = 0

    def find_or_register(self, filepath, arcname, size, mode):
        """Return canonical archive path if duplicate, else register this member and return None."""
        key = (size, mode, _sha256_file(filepath))
        canonical = self._by_hash.get(key)
        if canonical is not None:
            self.deduplicated_files += 1
            self.saved_bytes += size
            return canonical
        self._by_hash[key] = arcname
        return None


def env(variable, default=None):
    """Shortcut to return the expanded version of an environment variable"""
    return os.path.expandvars(
        os.environ.get(variable, default) if default else os.environ[variable]
    )


from .sanitize_version import sanitize_version  # noqa


def main():
    # if you get KeyErrors on the following lines, it's probably because you're not running in Gitlab CI
    git_ver = env('GIT_VER')  # output of git describe --always
    version = sanitize_version(
        git_ver
    )  # branch or tag we're building for (used for 'release' & URL)
    print('Git version: {}'.format(git_ver))
    print('Deployment version: {}'.format(version))

    if not version:
        raise RuntimeError('A version is needed to deploy')

    build_dir = env(
        'DOCS_BUILD_DIR'
    )  # top-level local build dir, where docs have already been built

    if not build_dir:
        raise RuntimeError('Valid DOCS_BUILD_DIR is needed to deploy')

    url_base = env(
        'DOCS_DEPLOY_URL_BASE'
    )  # base for HTTP URLs, used to print the URL to the log after deploying

    docs_server = env('DOCS_DEPLOY_SERVER')  # ssh server to deploy to
    docs_user = env('DOCS_DEPLOY_SERVER_USER')
    docs_path = env('DOCS_DEPLOY_PATH')  # filesystem path on DOCS_SERVER

    if not docs_server:
        raise RuntimeError('Valid DOCS_DEPLOY_SERVER is needed to deploy')

    if not docs_user:
        raise RuntimeError('Valid DOCS_DEPLOY_SERVER_USER is needed to deploy')

    docs_server = '{}@{}'.format(docs_user, docs_server)

    if not docs_path:
        raise RuntimeError('Valid DOCS_DEPLOY_PATH is needed to deploy')

    print('DOCS_DEPLOY_SERVER {} DOCS_DEPLOY_PATH {}'.format(docs_server, docs_path))

    tarball_path, version_urls = build_doc_tarball(version, git_ver, build_dir)

    deploy(version, tarball_path, docs_path, docs_server)

    print('Docs URLs:')
    doc_deploy_type = os.getenv('TYPE')
    for vurl in version_urls:
        url_paths = vurl.split('/')

        if len(url_paths) == 3:
            language, _, target = url_paths
            tag = '{}_{}'.format(language, target)
        else:
            language, _ = url_paths
            tag = '{}'.format(language)

        url = '{}/{}/index.html'.format(
            url_base, vurl
        )  # (index.html needed for the preview server)
        url = re.sub(
            r'([^:])//', r'\1/', url
        )  # get rid of any // that isn't in the https:// part
        print('[document {}][{}] {}'.format(doc_deploy_type, tag, url))

    # note: it would be neater to use symlinks for stable, but because of the directory order
    # (language first) it's kind of a pain to do on a remote server, so we just repeat the
    # process but call the version 'stable' this time
    do_deploy_stable = os.getenv('DEPLOY_STABLE')
    if is_stable_version(version) and do_deploy_stable:
        print('Deploying again as stable version...')
        tarball_path, version_urls = build_doc_tarball('stable', git_ver, build_dir)
        deploy('stable', tarball_path, docs_path, docs_server)


def deploy(version, tarball_path, docs_path, docs_server):
    def run_ssh(commands):
        """Log into docs_server and run a sequence of commands using ssh"""
        print('Running ssh: {}'.format(commands))
        subprocess.run(
            ['ssh', '-o', 'BatchMode=yes', docs_server, '-x', ' && '.join(commands)],
            check=True,
        )

    # copy the version tarball to the server
    run_ssh(['mkdir -p {}'.format(docs_path)])
    print(
        'Running scp {} to {}'.format(
            tarball_path, '{}:{}'.format(docs_server, docs_path)
        )
    )
    subprocess.run(
        ['scp', '-B', tarball_path, '{}:{}'.format(docs_server, docs_path)], check=True
    )

    tarball_name = os.path.basename(tarball_path)

    run_ssh(
        [
            'cd {}'.format(docs_path),
            'rm -rf ./*/{}'.format(
                version
            ),  # remove any pre-existing docs matching this version
            'tar -zxvf {}'.format(tarball_name),  # untar the archive with the new docs
            'rm {}'.format(tarball_name),
        ]
    )

    # Note: deleting and then extracting the archive is a bit awkward for updating stable/latest/etc
    # as the version will be invalid for a window of time. Better to do it atomically, but this is
    # another thing made much more complex by the directory structure putting language before version...


def build_doc_tarball(version, git_ver, build_dir):
    """Make a tar.gz archive of the docs, in the directory structure used to deploy as
    the given version"""
    version_paths = []
    tarball_path = os.path.join(build_dir, '{}.tar.gz'.format(version))

    # find all the 'html/' directories under build_dir
    html_dirs = sorted(glob.glob('{}/**/html/'.format(build_dir), recursive=True))
    print('Found %d html directories' % len(html_dirs))

    pdfs = sorted(glob.glob('{}/**/latex/build/*.pdf'.format(build_dir), recursive=True))
    print('Found %d PDFs in latex directories' % len(pdfs))

    try:
        os.remove(tarball_path)
    except OSError:
        pass

    disable_deduplication = os.getenv('DOCS_DEPLOY_DISABLE_DEDUPLICATE', '')
    deduplicator = (
        _HardlinkDeduplicator() if disable_deduplication in ('', '0') else None
    )
    canonical_targets = {}

    def tar_filter(ti, source_path, archive_path, make_group_writable=True):
        """Filter out _sources directories and deduplicate identical files with hard links."""
        if ti.name.endswith('/_sources'):
            return None

        if make_group_writable:
            ti.mode |= stat.S_IWGRP  # make everything group-writeable

        if deduplicator is None:
            return ti

        if ti.islnk():
            # Flatten filesystem hardlinks directly to the canonical REGTYPE member
            ti.linkname = canonical_targets.get(ti.linkname, ti.linkname)
            return ti

        if ti.isreg() and ti.size > 0:
            rel = posixpath.relpath(ti.name, archive_path)
            source_root = source_path.rstrip(os.sep) or source_path
            filepath = (
                source_root
                if rel == '.'
                else os.path.join(source_root, rel.replace('/', os.sep))
            )
            canonical = deduplicator.find_or_register(
                filepath, ti.name, ti.size, ti.mode & 0o7777
            )
            if canonical is not None:
                canonical_targets[ti.name] = canonical
                ti.type = tarfile.LNKTYPE
                ti.linkname = canonical
                ti.size = 0

        return ti

    try:
        with tarfile.open(tarball_path, 'w:gz') as tarball:
            for html_dir in html_dirs:
                # html_dir has the form '<ignored>/<language>/<target>/html/'
                target_dirname = os.path.dirname(os.path.dirname(html_dir))
                target = os.path.basename(target_dirname)
                language = os.path.basename(os.path.dirname(target_dirname))

                # when deploying, we want the top-level directory layout 'language/version/target'
                archive_path = posixpath.join(language, version)

                if target != 'generic':
                    archive_path = posixpath.join(archive_path, target)

                print("Archiving '{}' as '{}'...".format(html_dir, archive_path))
                tarball.add(
                    html_dir,
                    archive_path,
                    filter=functools.partial(
                        tar_filter,
                        source_path=html_dir,
                        archive_path=archive_path,
                        make_group_writable=True,
                    ),
                )
                version_paths.append(archive_path)

            for pdf_path in pdfs:
                # pdf_path has the form '<ignored>/<language>/<target>/latex/build'
                latex_dirname = os.path.dirname(pdf_path)
                pdf_filename = os.path.basename(pdf_path)
                target_dirname = os.path.dirname(os.path.dirname(latex_dirname))
                target = os.path.basename(target_dirname)
                language = os.path.basename(os.path.dirname(target_dirname))

                # when deploying, we want the layout 'language/version/target/pdf'
                archive_path = posixpath.join(language, version)

                if target != 'generic':
                    archive_path = posixpath.join(archive_path, target)

                archive_path = posixpath.join(archive_path, pdf_filename)

                print("Archiving '{}' as '{}'...".format(pdf_path, archive_path))
                tarball.add(
                    pdf_path,
                    archive_path,
                    filter=functools.partial(
                        tar_filter,
                        source_path=pdf_path,
                        archive_path=archive_path,
                        make_group_writable=False,
                    ),
                )
    except BaseException:
        try:
            os.remove(tarball_path)
        except OSError:
            pass
        raise

    if deduplicator is not None:
        print(
            'Deduplicated {} files ({:.2f} MiB saved via hard links)'.format(
                deduplicator.deduplicated_files,
                deduplicator.saved_bytes / (1024 * 1024),
            )
        )

    return (os.path.abspath(tarball_path), version_paths)


if __name__ == '__main__':
    main()
