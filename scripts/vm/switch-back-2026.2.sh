#!/usr/bin/env bash
# Runs INSIDE the VM: from the 2025.1 deployment back to 2026.2 (its config kept in /etc/kolla-2026.2, images cached).
set -u
step() { echo "$(date -u +%T) $*"; }
step destroy 2025.1; RELEASE=2025.1 ~/sandredu-scripts/kolla-aio-setup.sh destroy || { step FAILED destroy; exit 1; }
rm -f /var/log/sandredu-kolla/2025.1/destroy.done
step restore /etc/kolla-2026.2; sudo rm -rf /etc/kolla && sudo cp -a /etc/kolla-2026.2 /etc/kolla || { step FAILED restore; exit 1; }
rm -f /var/log/sandredu-kolla/destroy.done
# not "config": it would replace the restored configuration with Kolla's examples and new passwords
step deploy 2026.2; RELEASE=2026.2 ~/sandredu-scripts/kolla-aio-setup.sh deps bootstrap prechecks pull deploy postdeploy || { step FAILED openstack; exit 1; }
step sandredu 2026.2; RELEASE=2026.2 ~/sandredu-scripts/sandredu-deploy.sh role network deploy template || { step FAILED sandredu; exit 1; }
step all done
