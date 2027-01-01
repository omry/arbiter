---
title: Connect an Agent
---

Let your agent answer when you send it a WhatsApp message. An example script waits for
messages and starts the agent only when one arrives. Waiting uses no model tokens.

:::note[Provisional]
This is a temporary method, and the message format can change. Arbiter cannot notify
agents about new messages yet.
[Event subscriptions](https://github.com/omry/arbiter/issues/196) are planned and will
replace the script. It is an example that you can adapt, not a supported Arbiter component.
:::

:::warning
Anyone who can use your WhatsApp can give this agent instructions. Give the agent only
the permissions that you would accept in that case.
:::

## Set it up

1. [Enroll the account](./configure#enroll-the-account).
2. Install `jq` and the `arbiter` client. To receive files, the server must be
   0.9.4.dev8 or newer.
3. Get [`whatsapp-agent.sh`](https://github.com/omry/arbiter/blob/main/examples/whatsapp-agent/whatsapp-agent.sh).
   It runs on Linux and macOS. Change `account` if yours has a different name.
4. Start it, then send your agent a message in WhatsApp:

   ```bash
   bash whatsapp-agent.sh
   ```

The script now repeats what you write. To connect your agent, replace the `handle`
function.

## The handle function

The script calls `handle` for each message and sends what it prints as the reply. If it
prints nothing, there is no reply. If it returns an error, the script tells you in WhatsApp
that something went wrong.

The first argument is one JSON object:

```json
{
  "id": "<message id>",
  "from": "<your id>",
  "timestamp": "2026-12-30T09:15:00Z",
  "type": "image",
  "text": "What is this?",
  "file": {"path": "/tmp/tmp.x1/file.jpeg", "mime_type": "image/jpeg", "media_id": "<media id>"}
}
```

| Field | Content |
| --- | --- |
| `type` | `text`, `image`, `audio`, `video`, `document`, `sticker`, `reaction`, or `unsupported`. |
| `text` | The message, the caption of a file, or the emoji of a reaction. |
| `reply_to` | The ID of the quoted message, or of the message that a reaction is for. |
| `file` | The `path`, `mime_type`, `media_id`, and, if known, the `name`. `voice` is `true` for a voice message. |

Fields without a value are left out. If `file` has no `path`, the download failed. An
image, audio, video, document or sticker without `file` was withheld by the
[policy](./configure#policy-fields). The script deletes the file after `handle` ends.

### T3 Code

Create a thread in [T3 Code](https://t3.codes) and use it only for WhatsApp. Select the
permission mode that asks before each action. Run `t3 thread list` in the project's
directory to find the thread ID. The script must run on the same computer.

```bash title="handle for T3 Code"
handle() {
  local answer thread="<thread id>"
  answer=$(t3 thread send --wait "$thread" - \
    <<<"New WhatsApp message. Your final answer is sent as the reply: $1")
  case $? in
    0) echo "$answer" ;;
    2) echo "I need your answer or approval in T3 Code." ;;
    *) return 1 ;;
  esac
}
```

If the agent asks a question, your next WhatsApp message can answer it. You can approve
permission requests only in T3 Code. If you answer in T3 Code, the result appears only
there.

### Codex

Install and sign in to [Codex](https://developers.openai.com/codex/cli).

```bash title="handle for Codex"
handle() {
  local chat=codex-chat-id answer=$files/answer
  local prompt="New WhatsApp message. Your final answer is sent as the reply: $1"
  if [[ -s $chat ]]; then
    codex exec --sandbox read-only resume --skip-git-repo-check -o "$answer" \
      "$(<"$chat")" - <<<"$prompt" >&2
  else
    codex exec --sandbox read-only --json --skip-git-repo-check -o "$answer" - <<<"$prompt" |
      jq -r 'select(.type == "thread.started").thread_id' >"$chat"
  fi && cat "$answer"
}
```

The function continues one Codex chat, so Codex remembers the conversation. It keeps the ID
of the chat in `codex-chat-id`, in the directory where you start the script. To start a new
chat, stop the script and delete that file.

Codex can read files but not change them. The script sends the answers, so Codex does not
need access to Arbiter. Change both `--sandbox` options if the agent must do more.

## Limits

- For a new account, the script skips messages sent before it started. The first run shows
  one `validation_error`, which is expected.
- Run only one copy for each account. Two copies would take messages from each other.
- The script handles one message at a time. A new message waits until the agent finishes.
- An answer has at most 4096 characters. The rest is cut off.
- WhatsApp on iPhone hides the last lines of longer Hebrew messages. The script adds invisible
  characters to the end of each answer, so that those are hidden instead. In answers of more
  than about 3400 characters, there is not enough room for all of them.
- If Arbiter cannot send the answer, the error appears only in the terminal.
- If you stop the script while it is working, it does not handle the remaining messages
  later. You can [read them again](./behavior#reading-messages-again).
- The script is not told when you delete a message in WhatsApp.
