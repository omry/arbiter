---
title: T3 Code
---

Connect one [T3 Code](https://t3.codes) thread, so that its agent answers when you send it
a WhatsApp message. You can follow and continue the same conversation in T3 Code. For
other agents, see [Vanilla Agents](./vanilla-agents).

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
- Use the computer that runs T3 Code. The script needs its `t3` command.

## Create the thread

1. Create a thread in T3 Code and use it only for WhatsApp.
2. Select the permission mode that asks before each action. The agent has the permissions
   of the thread.
3. Find the thread ID. Run this in the project's directory:

   ```bash
   t3 thread list
   ```

## The script

Save this as `whatsapp-agent.sh` in its own directory. Set `thread` to the thread ID.
Change `account` if yours has a different name.

```bash title="whatsapp-agent.sh"
#!/usr/bin/env bash
# Pass new WhatsApp text messages to one T3 Code thread and send its answers back.
set -uo pipefail

account=bot
answer=agent-answer
thread="<thread id>"

ask_agent() {
  t3 thread send --wait "$thread" - <<<"$1" >"$answer"
  case $? in
    0) ;;
    2) echo "I need your answer or approval in T3 Code." >"$answer" ;;
    *) rm -f "$answer" ;;
  esac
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

## Questions and approvals

If the agent needs you, the script tells you in WhatsApp.

- **Questions:** read the question in T3 Code. Your next WhatsApp message can answer it.
- **Permission requests:** you can approve them only in T3 Code.

If you answer in T3 Code, the result appears only there.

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
