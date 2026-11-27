# A clean Ubuntu machine with systemd as PID 1, a login user with sudo, nothing fleet-related installed.
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive container=docker
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends make systemd systemd-sysv dbus dbus-user-session libpam-systemd \
      sudo curl ca-certificates openssl python3 git && rm -rf /var/lib/apt/lists/* \
 && useradd -m -s /bin/bash fleet && echo 'fleet ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/fleet \
 && systemctl mask systemd-logind.service getty.target console-getty.service 2>/dev/null; systemctl unmask systemd-logind.service
COPY gcloud-stub /usr/local/bin/gcloud
COPY token-server /usr/local/bin/token-server
COPY token-server.service /etc/systemd/system/token-server.service
RUN chmod 755 /usr/local/bin/gcloud /usr/local/bin/token-server && mkdir -p /var/lib/gstub && chmod 777 /var/lib/gstub \
 && systemctl enable token-server.service
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
