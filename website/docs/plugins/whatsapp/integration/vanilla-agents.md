---
title: Vanilla Agents
---

Connect an agent that you run from the command line, so that it answers when you send it
a WhatsApp message. The example uses [Codex](https://developers.openai.com/codex/cli). For
T3 Code, see [T3 Code](./t3-code).

:::note[Provisional]
This is a temporary method. Arbiter cannot notify agents about new messages yet, so a
script checks for them. [Event subscriptions](https://github.com/omry/arbiter/issues/196)
are planned and will replace it. The script is an example that you can adapt, not a
supported Arbiter component.
:::

The script waits for messages and starts the agent only when one arrives. Waiting uses no
model tokens. It passes each text message to the agent and sends the answer back.

:::warning
Anyone who can use your WhatsApp can give this agent instructions. Give the agent only
the permissions that you would accept in that case.
:::

## Before you start

- [Enroll the account](../configure#enroll-the-account).
- Install `jq` and the `arbiter` client.
- Install and sign in to `codex`.

## The script

Save this as `whatsapp-agent.sh` in its own directory. Change `account` if yours has a
different name.

```bash title="whatsapp-agent.sh"
#!/usr/bin/env bash
# Pass new WhatsApp text messages to one Codex chat and send its answers back.
set -uo pipefail

account=bot
answer=agent-answer
chat=codex-chat-id    # Remembers which Codex chat to continue.

ask_agent() {
  rm -f "$answer"
  if [[ -s $chat ]]; then
    codex exec --sandbox read-only resume --skip-git-repo-check -o "$answer" \
      "$(<"$chat")" - <<<"$1"
  else
    codex exec --sandbox read-only --json --skip-git-repo-check -o "$answer" - <<<"$1" |
      jq -r 'select(.type == "thread.started").thread_id' >"$chat"
  fi
}

since=0
while true; do
  # Waits up to 15 seconds for new messages. Waiting uses no model tokens.
  if ! updates=$(arbiter op run whatsapp:receive_updates --args "{\"account\": \"$account\"}"); then
    # A new account has no position yet. Set it, and skip messages sent before now.
    if arbiter op run whatsapp:receive_updates \
      --args "{\"account\": \"$account\", \"offset\": 0}" >/dev/null 2>&1; then
      since=$(date +%s)
    else
      sleep 30
    fi
    continue
  fi

  jq -c --argjson since "$since" '.result.updates[]?.entry[]?.changes[]?.value.messages[]?
    | select(.type == "text" and (.timestamp | tonumber) >= $since)' <<<"$updates" |
    while IFS= read -r message; do
      ask_agent "New WhatsApp message. Your final answer is sent as the reply: $message"
      if [[ ! -s $answer ]]; then
        echo "No answer to: $message" >&2
        continue
      fi
      arbiter op run whatsapp:send_message --args "$(
        jq -n --arg account "$account" --argjson message "$message" --rawfile answer "$answer" '{
          account: $account,
          participant_id: $message.from,
          reply_to_message_id: $message.id,
          message: {type: "text", text: {body: $answer[:4096]}}
        }'
      )" </dev/null
    done
done
```

Start it in that directory, then send your agent a message in WhatsApp:

```bash
bash whatsapp-agent.sh
```

The script continues the same Codex chat, so Codex remembers the conversation. To start a
new one, stop the script and delete `codex-chat-id`.

Codex can read files but not change them. The script sends the answers, so Codex does not
need access to Arbiter. Change both `--sandbox` options if the agent must do more.

## Use another agent

Replace the `ask_agent` function with the command that runs your agent. It must write the
answer to the file named in `$answer`.

## Limits

- For a new account, the script skips messages sent before it started. The first run shows
  one `validation_error`, which is expected.
- Run only one copy for each account. Two copies would take messages from each other.
- The script handles one message at a time. A new message waits until the agent finishes.
- The script ignores media, reactions, and other messages without text.
- The script skips a message if the agent fails to answer or Arbiter cannot send the
  answer. The error appears in the terminal.
- If you stop the script while it is working, it does not handle the remaining messages
  later. You can [read them again](../behavior#reading-messages-again).
