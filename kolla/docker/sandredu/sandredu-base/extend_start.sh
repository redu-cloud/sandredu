#!/bin/bash

SANDREDU_LOG_DIR="/var/log/kolla/sandredu"
if [[ ! -d "${SANDREDU_LOG_DIR}" ]]; then
    mkdir -p ${SANDREDU_LOG_DIR}
fi
if [[ $(stat -c %U:%G ${SANDREDU_LOG_DIR}) != "sandredu:kolla" ]]; then
    chown sandredu:kolla ${SANDREDU_LOG_DIR}
fi
if [[ $(stat -c %a ${SANDREDU_LOG_DIR}) != "755" ]]; then
    chmod 755 ${SANDREDU_LOG_DIR}
fi

# [oslo_concurrency] lock_path: the service user must be able to make lock files there (oslo.messaging's reply-queue
# manager makes one on the first RPC call); a directory a root process made first broke every RPC call of the API
SANDREDU_LOCK_DIR="/var/lib/sandredu/tmp"
if [[ -d /var/lib/sandredu ]]; then
    mkdir -p ${SANDREDU_LOCK_DIR}
    if [[ $(stat -c %U ${SANDREDU_LOCK_DIR}) != "sandredu" ]]; then
        chown -R sandredu: ${SANDREDU_LOCK_DIR}
    fi
fi

. /usr/local/bin/kolla_sandredu_extend_start
