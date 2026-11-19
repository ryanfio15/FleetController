# Build context is the repository root, like every other service here, so that
# `docker build -f services/<svc>/Dockerfile .` works uniformly in fc.sh and
# CI. This one has nothing to copy from libs/ — there is no build step at all,
# which is the point: the three files in public/ are the shipped artefact.
FROM nginx:1.27-alpine

COPY services/web-ui/nginx.conf /etc/nginx/conf.d/default.conf
COPY services/web-ui/public /usr/share/nginx/html

# web-ui was the only image running as root, and the only internet-facing one:
# the other four all drop to uid 10001. Nothing here needed root — EXPOSE 8080
# is already unprivileged — so the master process was running as root purely by
# omission, and that single omission blocked a namespace-wide
# `runAsNonRoot: true`.
#
# `nginx:1.27-alpine` plus a chown, rather than switching the base image to
# nginxinc/nginx-unprivileged. The unprivileged image moves the pid file and the
# scratch paths to /tmp, which would need a *new* emptyDir in the manifest to
# stay compatible with its `readOnlyRootFilesystem: true`. This route needs no
# manifest change at all: nginx keeps writing its pid to /var/run and its
# scratch space to /var/cache/nginx, which deploy/k8s/base/web-ui.yaml already
# backs with emptyDirs for exactly that reason, and the chown below is what
# makes them writable by a non-root master. It also avoids a second base image
# to track when these get pinned by digest.
#
# uid/gid 101 is the `nginx` user in the official alpine image. That number is
# the contract with the manifest's securityContext (runAsUser: 101,
# runAsNonRoot: true) — changing it here without changing it there gives a pod
# that cannot write its own pid file.
# `/run`, not `/var/run`. On Alpine /var/run is a symlink to ../run, and
# BusyBox's `chown -R` does **not** dereference a symlink named on the command
# line the way GNU coreutils does -- it retargets the link itself and never
# touches the directory. Chowning /var/run therefore left /run root-owned 0755,
# and nginx as uid 101 died at startup with
#
#   nginx: [emerg] open() "/run/nginx.pid" failed (13: Permission denied)
#
# which is a hard failure of the only internet-facing service. `docker build
# --check` cannot see it; it was found by running the image, and the run is
# pinned in the report rather than inferred from the chown's intent.
#
# Naming /run also keeps this correct under the cluster's
# `readOnlyRootFilesystem: true`, where deploy/k8s/base/web-ui.yaml already
# mounts an emptyDir over this path -- so no manifest change is needed, which
# is the whole reason for preferring this to nginxinc/nginx-unprivileged (that
# image puts the pid under /tmp and would force a *new* emptyDir on Wave 2).
#
# The sed drops `user nginx;`: the master no longer runs as root, so that
# directive is a no-op nginx warns about on every start. Kept above the RUN
# rather than inside the `\` continuation -- BuildKit strips an indented
# comment there, but under a parser that did not, the shell would treat `#` as
# a comment and silently swallow the `&& sed`. Not a dependency worth having in
# the hunk whose job is to not break startup.
RUN chown -R nginx:nginx /var/cache/nginx /run \
    && sed -i '/^user  *nginx;/d' /etc/nginx/nginx.conf

USER 101

EXPOSE 8080
