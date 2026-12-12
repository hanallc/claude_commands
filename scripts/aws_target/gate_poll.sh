#!/bin/sh
# Run the short commands in one AWS gate unit.
set +x
set -uf
unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN CLAUDE_PYTHON

launch=no
if [ "$1" = --launch ]; then
    launch=yes
    shift
fi
folder=$1
shift
here=${0%/*}

gate() {
    if [ "$launch" = no ]; then
        "$here/../lib/py" "$here/cloud_gate.py" "$@"
    elif [ "$1" = --poll-config ]; then
        "$here/../lib/py" -I "$here/cloud_gate.py" "$@"
    else
        "$CLOUD_GATE_FORK_PYTHON" -I -S "$here/gate_fork_waiter.py" \
            --memory-max-mib "$CLOUD_GATE_FORK_MEMORY_MIB" scripts.aws_target.cloud_gate "$@"
    fi
}

artifact_etags() {
    # Only curl reads the credentials from this pipe. Never print its configuration.
    awk -v url="https://$bucket.s3.$region.amazonaws.com/" '
        { sub(/\r$/, "") }
        /^[[:space:]]*\[/ {
            selected = ($0 ~ /^[[:space:]]*\[build-scaler\][[:space:]]*$/)
            next
        }
        selected && /=/ {
            split_at = index($0, "=")
            name = substr($0, 1, split_at - 1)
            value = substr($0, split_at + 1)
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", name)
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", value)
            if (name == "aws_access_key_id") access = value
            if (name == "aws_secret_access_key") secret = value
            if (name == "aws_session_token") token = value
        }
        END {
            if (access !~ /^[[:alnum:]_+=\/.\-]+$/ || secret !~ /^[[:alnum:]_+=\/.\-]+$/ ||
                (token != "" && token !~ /^[[:alnum:]_+=\/.\-]+$/)) exit 1
            printf "url = \"%s\"\nuser = \"%s:%s\"\n", url, access, secret
            if (token != "") printf "header = \"x-amz-security-token: %s\"\n", token
        }
    ' "$AWS_SHARED_CREDENTIALS_FILE" 2>/dev/null |
        curl -q -K - --silent --fail --max-time "$api_timeout_s" --aws-sigv4 "aws:amz:$region:s3" \
            --get --data-urlencode 'list-type=2' --data-urlencode "prefix=$prefix" 2>/dev/null |
        awk -v prefix="$prefix" '
            BEGIN { RS = "<" }
            /^Contents>/ { key = ""; etag = "" }
            /^Key>/ { key = substr($0, 5) }
            /^ETag>/ { etag = substr($0, 6) }
            /^\/Contents>/ { tags[key] = etag }
            /^\/ListBucketResult>/ { complete = 1 }
            END {
                if (!complete) exit 1
                printf "%s|%s|%s\n", tags[prefix "result.json"], tags[prefix "gate.log"], tags[prefix "boot-error.json"]
            }
        '
}

poll() {
    config=$(gate --poll-config "$folder" "$@") || return 1
    read -r result_poll_s instance_check_s api_timeout_s bucket region prefix check_at <<EOF
$config
EOF
    previous='||'
    while :; do
        current=$(artifact_etags) || current=$previous
        now=$(date +%s) || return 1
        if [ "$current" != "$previous" ] || [ "$now" -ge "$check_at" ]; then
            next=$(gate --step "$folder" "$@") || return "$?"
            check_at=${next:-$((now + instance_check_s))}
            previous=$current
        fi
        sleep "$result_poll_s" || return "$?"
    done
}

if [ "$launch" = no ]; then
    poll "$@"
    exit "$?"
fi

status=0
gate --launch "$folder" "$@" || status=$?
if [ "$status" -eq 0 ]; then
    poll "$@" || status=$?
fi
case "$status" in
    10|11|12) gate --finish "$folder" "$@" ;;
    *) exit "$status" ;;
esac
