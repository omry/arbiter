#!/usr/bin/env bash
# Pass each new WhatsApp message to your agent and send its answer back.
# Replace the handle function. The rest of the script stays the same.
# Documentation: https://github.com/omry/arbiter/blob/main/website/docs/plugins/whatsapp/integration.md
set -uo pipefail

account=bot
files=$(mktemp -d) || exit    # Holds the file of the current message.
trap 'rm -rf "$files"' EXIT

# Handle one message. $1 is one JSON object. Fields without a value are left out.
#   id, from, timestamp, type
#   text      the message, the caption of a file, or the emoji of a reaction
#   reply_to  the ID of the quoted message, or of the message that a reaction is for
#   file      path, mime_type, name, voice, media_id
#             Without a path, the file is not available.
# Print the answer, or nothing to send no reply. Return an error if it failed.
# The file is deleted afterwards. This example only describes the message.
handle() {
  local type path
  type=$(jq -r .type <<<"$1")
  path=$(jq -r '.file.path // ""' <<<"$1")
  if [[ $type == reaction ]]; then
    return
  elif [[ $type == text ]]; then
    echo "You wrote: $(jq -r .text <<<"$1")"
  elif [[ -n $path ]]; then
    echo "You sent a file of type $type, with $(wc -c <"$path" | tr -d ' ') bytes."
  else
    echo "I cannot read this message."
  fi
}

# Run an Arbiter operation. $1 is its name. The other arguments build its JSON input.
run() {
  local operation=$1
  shift
  arbiter op run "whatsapp:$operation" --args "$(jq -nc --arg account "$account" "$@")" </dev/null
}

# Show "typing" for message $1, which also marks it as read.
show_typing() {
  run typing --arg id "$1" '{account: $account, message_id: $id, active: true}' >/dev/null 2>&1
}

# Download the file with media ID $1 to $2.
download() {
  local url
  url=$(run download_media --arg id "$1" '{account: $account, media_id: $id}' |
    jq -er .result.artifact.url) && arbiter artifact save "$url" "$2" </dev/null
}

# Turn WhatsApp message $1 into the JSON object for handle, and download its file.
prepare() {
  local message path
  message=$(jq -c '.[.type] as $content | {
    id, from, type,
    timestamp: (.timestamp | if . then tonumber | todate else null end),
    text: ($content.body // $content.caption // $content.emoji),
    reply_to: (.context.id // $content.message_id),
    file: (if $content.id then
      {mime_type: $content.mime_type, name: $content.filename, voice: $content.voice, media_id: $content.id}
    else null end)
  } | del(.. | nulls)' <<<"$1")
  if jq -e .file <<<"$message" >/dev/null; then
    # The sender chose the name, so take only a plain extension from it.
    path=$files/file.$(jq -r '(.file.name // "" | capture("\\.(?<e>[A-Za-z0-9]{1,8})$").e)
      // (.file.mime_type | capture("/(?<e>[a-z0-9]+)").e)' <<<"$message")
    if download "$(jq -r .file.media_id <<<"$message")" "$path" >/dev/null; then
      message=$(jq -c --arg path "$path" '.file = {path: $path} + .file' <<<"$message")
    fi
  fi
  echo "$message"
}

since=0
while true; do
  # Waits up to 15 seconds for new messages. Waiting uses no model tokens.
  if ! updates=$(run receive_updates '{account: $account}'); then
    # A new account has no position yet. Set it, and skip messages sent before now.
    if run receive_updates '{account: $account, offset: 0}' >/dev/null 2>&1; then
      since=$(date +%s)
    else
      sleep 30
    fi
    continue
  fi

  jq -c --argjson since "$since" '.result.updates[]?.entry[]?.changes[]?.value.messages[]?
    | select(.timestamp == null or (.timestamp | tonumber) >= $since)' <<<"$updates" |
    while IFS= read -r message; do
      message=$(prepare "$message")
      id=$(jq -r .id <<<"$message")
      show_typing "$id"
      # WhatsApp hides "typing" after 25 seconds, so repeat it until the answer is ready.
      while sleep 20; do show_typing "$id"; done &
      typing=$!
      answer=$(handle "$message" </dev/null) || answer="Something went wrong with this message."
      pkill -P "$typing"
      kill "$typing" 2>/dev/null
      wait "$typing" 2>/dev/null
      rm -rf "${files:?}"/*
      [[ -n $answer ]] || continue
      # Arbiter refuses a linked reply to a message that it could not read. The first cut
      # keeps a very long answer within the size limit of an argument.
      # WhatsApp on iPhone does not show the last lines of Hebrew messages of about three lines or
      # more. End each answer with invisible characters, so that those are hidden instead. Blank
      # lines or one such character are not enough. Longer messages need more of them.
      run send_message --argjson message "$message" --arg answer "${answer:0:20000}" '{
        account: $account,
        participant_id: $message.from,
        message: {type: "text", text: {body: (
          $answer[:4096] | (. + "\u2800" * (length / 5 + 20 | floor))[:4096]
        )}}
      } | if $message.type == "unsupported" then . else .reply_to_message_id = $message.id end'
    done
done
