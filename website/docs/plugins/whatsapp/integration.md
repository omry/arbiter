---
title: Integration methods
---

These methods connect an agent to WhatsApp, so that it answers when you send it a
message.

| Method | Status |
| --- | --- |
| [Polling script](#polling-script) | Available, with examples for [Codex](#codex) and [T3 Code](#t3-code). |
| Event subscriptions | [Planned](https://github.com/omry/arbiter/issues/196). Arbiter will notify the agent, so no script is needed. |

## Polling script

A small script waits for messages and starts the agent only when one arrives. Waiting
uses no model tokens. The script passes each text message to the agent and sends the
answer back.

:::warning
Anyone who can use your WhatsApp can give this agent instructions. Give the agent only
the permissions that you would accept in that case.
:::

Before you start:

- [Enroll the account](./configure#enroll-the-account).
- Install `jq` and the `arbiter` client.
- For a new account, receive messages once yourself. This sets the starting position:

  ```bash
  arbiter op run whatsapp:receive_updates --args '{"account": "bot", "offset": 0}'
  ```

### Codex

This version continues the same [Codex](https://developers.openai.com/codex/cli) chat, so
Codex remembers the conversation. Install and sign in to `codex` first.

Save this as `whatsapp-agent.sh` in its own directory. Change `account` if yours has a
different name.

```bash title="whatsapp-agent.sh"
#!/usr/bin/env bash
# Pass new WhatsApp text messages to an agent and send its answers back.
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

while true; do
  # Waits up to 15 seconds for new messages. Waiting uses no model tokens.
  if ! updates=$(arbiter op run whatsapp:receive_updates --args "{\"account\": \"$account\"}"); then
    sleep 30
    continue
  fi

  jq -c '.result.updates[]?.entry[]?.changes[]?.value.messages[]?
    | select(.type == "text")' <<<"$updates" |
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

Codex can read files but not change them. The script sends the answers, so Codex does not
need access to Arbiter. Change both `--sandbox` options if the agent must do more. To
start a new conversation, stop the script and delete `codex-chat-id`.

### T3 Code

This version sends the messages to one [T3 Code](https://t3.codes) thread. You can follow
and continue the same conversation in T3 Code. Run the script on the computer that runs
T3 Code.

1. Create a thread in T3 Code and use it only for WhatsApp.
2. Select the permission mode that asks before each action. The agent has the permissions
   of the thread.
3. Find the thread ID. Run this in the project's directory:

   ```bash
   t3 thread list
   ```

4. In the script above, replace the `chat=` line and the `ask_agent` function with this:

```bash
thread="<thread id>"

ask_agent() {
  t3 thread send --wait "$thread" - <<<"$1" >"$answer"
  case $? in
    0) ;;
    2) echo "I need your answer or approval in T3 Code." >"$answer" ;;
    *) rm -f "$answer" ;;
  esac
}
```

If the agent asks a question, the script tells you in WhatsApp. Read the question in T3
Code. Your next WhatsApp message can answer it. Permission requests are different: you can
approve them only in T3 Code. If you answer in T3 Code, the result also appears only
there.

### Other agents

Replace `ask_agent` with the command that runs your agent. It must write the answer to the
file named in `$answer`.

### Limits

- Run only one copy for each account. Two copies would take messages from each other.
- The script handles one message at a time. A new message waits until the agent finishes.
- The script ignores media, reactions, and other messages without text.
- The script skips a message if the agent fails to answer or Arbiter cannot send the
  answer. The error appears in the terminal.
- If you stop the script while it is working, it does not handle the remaining messages
  later. You can [read them again](./behavior#reading-messages-again).
