# Voice

Talk to agents with the microphone, and have their replies read aloud. The built-in speech server does both on your server's CPU, and [speech servers of your own](#speech-servers) can add voices and models. Nothing goes to a cloud service, and what you say isn't kept.

## Turn it on

**Settings → Voice** lists your speech servers, the built-in one first. Choose its listening model and press **Turn on voice**. Agent HQ then:

1. pulls its image ([Speaches](https://github.com/speaches-ai/speaches), MIT; x86 and ARM, about 1 GB to download)
2. creates the container `ahq-speech` on the network hq shares, as `speech`
3. downloads two models into the volume `ahq-speech-models`: [faster-whisper](https://github.com/SYSTRAN/faster-whisper) to listen and [Kokoro](https://huggingface.co/hexgrad/Kokoro-82M) (Apache 2.0) to speak
4. checks that it works, by speaking a sentence, transcribing it and comparing the words

The page shows each stage. It needs Agent HQ's Docker access, like [desktops and workbenches](desktops-and-workbenches.md).

The choices below the servers (**Listen with**, **Show words while I talk** and **Speak with**) count once you press **Save**. The page then reads them back from Agent HQ and says **Saved**, or what wasn't saved and why. What you do on a server's card, such as **Remove** or **Restart**, happens at once.

The microphone also needs HTTPS (or `localhost`): browsers don't give it to a page served over plain HTTP. See [Sign-in and HTTPS](deployment.md#sign-in-and-https). Reading aloud works either way.

## Talk

The microphone is next to the paperclip in the message box.

- **Tap** it to start and again to finish, or **hold** it while you talk.
- What you said lands in the message box, so you can check it and press Send. With [**Send what I say right away**](#how-voice-behaves-per-agent-and-per-chat), it's sent as soon as it's written down. It's never sent by itself when the box already had text in it.
- **Cancel** throws the recording away. One stops by itself after five minutes.
- With a speech server that can, [your words appear while you talk](#your-words-while-you-talk).
- Your agents' names go along as a hint, so they're spelled the way you spell them.
- Silence gives no text. Whisper makes words up for silence, so voice detection is asked first.

Approvals are never given by voice: a request to run a tool waits for your click, as before. In voice mode [you hear that one is waiting](#when-an-agent-needs-you).

### Your words while you talk

Without this, the text comes once you've finished. With a [speech server of your own](#listening-live) that listens live, it appears in the message box as you say it. Choose the model under **Settings → Voice → Show words while I talk**. It's **Off** until you do, and the choice is only there when one of your servers has such a model.

- Your words come after any text that was already in the box. You can't type in it or send it until you've finished and the last words are in.
- **Cancel** puts the box back as it was.
- **Send what I say right away** works as before: once, when the text is complete, and only if the box was empty.
- **Nothing you said is lost when it fails.** Your browser keeps recording too. If the live model is away, busy with somebody else or stops halfway, the line above the message box says why, and the recording is written down with **Listen with** when you finish. That text replaces the words that did come. So you still need something under **Listen with**.
- In some browsers, mostly Firefox, sound can take a moment to start the first time after the page is opened. If some of it was missed, the recording is used that time.
- Your agents' names don't go along as a hint, so names may be spelled differently than with **Listen with**.
- It's for the microphone in a chat. Voice mode and recordings for a voice use **Listen with**.

## Voice mode: a conversation without your hands

The button with the sound waves, next to the microphone, starts it. A bar above the message box shows whether the agent is listening, thinking or talking. It needs both a listening and a speaking model.

- **Just talk.** When you pause for about 0.7 seconds, what you said is written down and sent. If it sounds unfinished ("turn it on and…"), it waits longer.
- **The answer starts with its first sentence,** while the agent is still writing the rest, in the agent's own voice.
- **Talk over it to interrupt.** The speech pauses at once. If you said something, it stops for good and your words are sent. If it was only a cough, it goes on where it was. When that happens again within a few seconds, it takes a louder voice to pause the agent for the next five minutes. The round button stops it too.
- **Short updates** tell you where the work is when it takes a while: "Scarlett is on step 2 of 4: check the backup logs." The first comes after about 10 seconds of silence, others when something changed, and fewer and fewer when nothing does. While you talk they wait, and are left out if that takes more than a few seconds. Turn them off [for an agent or a chat](#how-voice-behaves-per-agent-and-per-chat).
- **Ask "How's it going?"** at any time ("Any progress?" and "Is Scarlett done yet?" work too). You get an answer at once, from the agent's plan and the tasks it handed out. The work isn't interrupted, and both your question and the answer are in the chat. Ask anything more ("How's it going with the backup?") and it goes to the agent.
- **While it works,** what you say reaches the agent at its next action, as in [a typed chat](agents.md#messages-while-an-agent-is-working). Talking over an agent that's still writing interrupts it; talking over an update only stops the update.
- **Mute** keeps voice mode on without listening. **End** closes the microphone. So do leaving the chat and ten minutes without a word.

In voice mode an agent is told that you hear the answer, so it keeps it to a few sentences. It also thinks less and works in one run instead of [next actions](agents.md#next-actions-big-requests-worked-one-step-at-a-time), so give it big jobs by typing. Typed messages aren't affected.

**What isn't said.** Code and tables are pointed to, and so is the rest of an answer after about 1,200 characters. Before an agent uses a tool it says what it's about to do. After that you hear only updates until its reply is final, because the reply may still be [sent back to be fixed](agents.md#checking-a-reply-against-what-was-read).

**How long an answer takes** is shown in the bar: from when you stopped talking to the first sound, and how much of that was listening, thinking and speaking. Listening includes the pause. To make it shorter: keep the voice's model loaded, choose a faster listening model, or give the agent a faster model.

**In Phoenix,** each of these answers is a trace named `voice answer <agent>` in the chat's session, linked to the turn that made it. It divides the same time further, so you can see what a slow answer waited for:

| Span | What it covers |
|---|---|
| `listening` | From when you stopped talking until your words were sent. Inside it is the listening model, by name. The rest is mostly the pause that tells the page you're done. |
| `thinking` → `getting ready` | Until the agent's model is asked: waiting for a worker, memory, tools. |
| `thinking` → `working` | Requests and tools before the one that answers, including work by colleagues. Only when there was any. |
| `thinking` → the model, by name | The request that answers, until its first sentence. After tools were used, until the reply is complete. |
| `thinking` → `checking the reply` | From a complete reply until it may be said. Only when it took time. |
| `speaking` | From the first sentence to its first sound. Inside it is the speaking model, by name. |

The times are also attributes, such as `agent_hq.voice.thinking_s`, to filter and compare by. The log of the `hq` container has a line for each answer (`voice answer from ...`), with or without Phoenix. *How's it going?* and spoken updates aren't recorded. When you add something while the agent is already working, `thinking` isn't divided.

**Good to know**

- The microphone is open only while the bar is shown. Sound goes to the listening server when someone seems to be talking, and isn't kept.
- The browser removes the agent's own voice from what the microphone hears. It needs a few seconds of the voice to learn that, so at the start of a conversation it takes a louder voice to interrupt. What still gets through can pause it a few times, until Agent HQ has adjusted. After that you may have to speak up to interrupt it. Turning the volume down or using headphones helps. Noise that goes on, like a fan, is recognized after about three seconds.
- On a phone, keep the page in front: the browser closes the microphone when you switch away or the screen locks. Voice mode keeps the screen on.
- Approvals still need your click on the card in the chat. "Yes" said aloud doesn't count.

**API:** `voice: true` with `POST /api/threads/{id}/messages`. What to say comes as `reply_say` events on the conversation's WebSocket, with `agent_id`, `job_id`, `n` (goes up with each model request), `text`, `voice` and `model`; the last has `done`. `ask: true` on a `say_update` means that an agent needs you. `reply_waits` means that the agent went on to use a tool. Updates come as `say_update`, with `answer: true` when you asked; they're made from Agent HQ's own records, without a model.

### Huddles

In a [huddle](agents.md#huddles-several-agents-in-one-chat) each agent answers in its own voice, one after another. The bar says who is talking and who is still thinking.

- **Say who you mean:** "Scarlett, what do you think?", "Duke and Scarlett, ..." or "What about you, Duke?". It's for that agent, as if you had typed `@`. A name in passing ("ask Scarlett", "Duke said") doesn't count. Names are matched by sound as far as possible: "High Tech" is Hi-Tech.
- **"Everyone, ..."** (or everybody, team, all of you) asks them all.
- **Follow-ups stay with the agent you named,** for three minutes after it answered: "And tomorrow?" goes to whoever told you about today. Say another name to move on. Without a name, messages go to the lead, or to whoever the router picks.
- **Talk over an agent** and your words go to that one. It also drops what the others were waiting to say; their answers are in the chat. The **round button** only skips to the next one.
- **Bring someone in** by name, with a pause after it: "Breaker, can you join us?"
- **When agents hand off to each other,** the next one is heard too. What a delegate found is read as its short summary.
- Agents with the same voice say their name first. Give each [a voice of its own](#voices) to avoid that.

### When an agent needs you

When an agent stops for your approval, or for you to take over its desktop, you hear it at once in that agent's voice: "Lifeline here. I need your OK to restart service on lab ops: service backup. The card is in the chat." This works for any agent in the conversation, also one that another agent handed work to, and with updates turned off.

- **The decision stays a tap.** If you say "yes" or "go ahead", you're told to use the card, and nothing is approved. Speech can be misheard, and a voice in the room isn't always yours.
- **Only short details are read.** A command, a long text or anything secret is left for the card, so read it there before you approve.
- While it waits, an update reminds you now and then.

### A faster model for voice mode

Under **Settings → Agents → Voice**, **Voice mode model** is the model that answers when you talk with the agent in voice mode. Leave it empty to use the agent's own. A small or local model answers sooner, usually with less thought.

- **What you type goes to the agent's own model,** also in the same chat. Both see the whole conversation.
- **Harder questions:** the voice mode model can hand one to the agent's own model with `escalate`. That one also takes over at once when the voice mode model fails, instead of the agent's fallback model. The chat says so each time. It then thinks as much as the agent is set to, so that answer takes longer.
- **What you say while the agent works on something you typed** goes to that work, on its own model.
- **Images** you attached are looked at by the agent's vision model, or its own model if it has none.
- Choose a model that can use tools, on a server that has it loaded. A server that runs one model at a time has to switch first, which can take longer than it saves. A model with a small context window makes a long chat be summarized sooner.

## How voice behaves, per agent and per chat

Each agent has these under **Settings → Agents → Voice**:

| | |
|---|---|
| **Read new replies aloud** | in the chat you have open (off) |
| **Only the start of long ones** | about 600 characters (off) |
| **Send what I say right away** | instead of putting it in the message box first (off) |
| **Short updates while it works** | in voice mode (on) |

To change them for one chat, use the speaker at the top of it for reading aloud, and the arrow beside it for all four. That's remembered for that chat in that browser, so a chat can be read aloud on your phone and stay silent at your desk. **Back to …'s settings** undoes it. In a huddle each reply follows its own agent's settings, and what you change in the chat goes for every agent in it.

## Hear replies

- The **speaker** under a reply reads it from the start. Click again to stop.
- The speaker at the top of a chat (**Read aloud**) reads new replies as they arrive in the chat you have open, one after another. With **Only the start of long ones**, a long reply is cut at about 600 characters, followed by "The rest is in the chat"; its own speaker button still reads all of it.
- Code blocks and tables are pointed to, not read. Link addresses, a list of sources at the end and Markdown marks are left out.
- A reply is made in parts, short ones first so sound starts early, and up to three ahead of what you hear so there are no gaps.
- If a part fails it's tried once more. If reading stops for any other reason, the chat says why above the message box.
- Starting to talk, or leaving the chat, stops the reading.

## Voices

**Speak with** on Settings → Voice is the default voice. Give an agent its own under **Settings → Agents → Voice**. First pick the **speech model**, then one of the voices it has; **Hear it** plays a sample. **Kokoro (built in)** is the built-in server's model, and the others are your speech servers'. In a huddle, each agent is read in its own voice. A voice the server no longer has falls back to the default. A voice can also come from [a speech server of your own](#speech-servers). Kokoro has voices for American and British English and several other languages; each reads its own language best.

## Speech servers

The built-in server is a container that Agent HQ deploys and looks after. It listens with Whisper and speaks with Kokoro; its card on Settings → Voice has its voices to hear, and **Settings** for the listening model, CPUs and memory.

A speech server of your own runs wherever you like, and Agent HQ only knows its address. It adds its voices to the stock ones, and can make a voice from a recording. Agent HQ is tested with [qwentts.cpp](https://github.com/ServeurpersoCom/qwentts.cpp)'s `tts-server`, which runs Qwen3-TTS (Apache 2.0) on a GPU or a fast CPU. For voices from recordings it needs a **Base** model. Other servers with the same endpoints can work for their built-in voices (`GET /v1/audio/voices`, and `POST /v1/audio/speech` with `response_format: pcm` at 24 kHz).

**Settings → Voice → Add speech server** takes a name and an address, like `http://speech.example.com:8880`, and a key if it needs one. It's tried before it's saved. Its models then appear wherever a voice is chosen, each with the voices it speaks and the server's name after it.

- **Sound starts early:** it's passed on to the browser while the server makes it.
- **When it's away,** a stock voice reads instead, and the chat says so. That needs the built-in server to be on. hq looks at each server every minute, and goes back to it once it answers.
- **When only one of its models has trouble,** the others keep speaking. The chat says what the server's reason was.
- **It isn't a model provider.** A speech model can't think for an agent, so it isn't listed with the others.

### Listening on another server

**Listen with** on Settings → Voice chooses what turns your speech into text, in chats and for the transcript of a recording. It's the built-in server unless you choose another. One of yours shows up there when it has a model that listens:

- the server says so in `GET /v1/models`, with `"can_transcribe": true` on that model (or Speaches' `"task": "automatic-speech-recognition"`), or
- you type the model's name in under **Edit → Listening model**. It's tried before it's saved. A server like that needs no voices.

It's asked through OpenAI's `POST /v1/audio/transcriptions`, with your agents' names as `prompt`. What the browser records is WebM or MP4; a server that turns that down gets WAV from then on. When the server is away or fails, the built-in one listens instead and the page says why. While the built-in server is on, it also checks first whether anyone spoke.

### Listening live

A server can have a model that gives the text while someone is still talking. It says so in `GET /v1/models`, with `"can_transcribe_live": true` on that model. The server's card then shows **Listens live with**, and the model can be chosen under **Show words while I talk**. It can't be chosen under **Listen with** unless it also has `can_transcribe`.

Agent HQ connects to it as a WebSocket, with the server's API key: `GET /v1/realtime?intent=transcription`, in the form of OpenAI's Realtime API.

- It sends `session.update` (16-bit mono sound at 24 or 16 kHz, the model, no turn detection), then `input_audio_buffer.append` while you talk and `input_audio_buffer.commit` when you finish.
- The server sends `conversation.item.input_audio_transcription.delta` with each new piece of text, and `...completed` with the whole `transcript`. An `error` ends it.
- Text is only added to, never changed. Pieces are joined as they come, without spaces between them.
- A server that is listening to somebody else closes the connection with code 1013. That doesn't count as a failure, so the next recording tries again. After any other failure the live model is left alone for 30 seconds.

The connection is open only from when you start until the text is complete, and closes at once on **Cancel** or when the page goes away.

### Several speech models

A server can have more than one speech model and say which of them speak each voice. **Settings → Voice** then lists them, with the default one and which are loaded, and has a **Hear** button per model, so you can compare how the same voice sounds.

Each of them is an entry of its own in the list of speech models, for an agent and for the default voice, and shows only the voices it can speak. Switching between models keeps the voice if the new one speaks it too. If the server stops offering the model you chose, the voice's usual one speaks.

A model that **loads when needed** takes several seconds for the first words, and again after it has been idle. On a server too small to hold two at once, agents on different models can keep each other waiting, most of all in a huddle.

For this, a server adds to what's listed above:

- `GET /v1/models`: `default`, `loaded` and `can_clone` for each model, and what it needs to make a voice: `max_reference_seconds` (its longest recording) and `needs_transcript`. A model that doesn't say counts as 30 seconds, with the text
- `GET /v1/audio/voices`: `models` (their IDs) and `default_model` for each voice

`POST /v1/audio/voices` then has a `default_model`: the one you made the voice for, or else the server's default.

It gets `model` in a request to speak only when one was chosen. A `400` or `404` counts for that request alone. A `503` sets the model aside for as long as `Retry-After` says, other failures for 30 seconds.

### A voice from a recording

**+ New voice from a recording**, on a server that can make them:

1. If the server's [models differ](#several-speech-models) in what they need, choose which should speak the voice: all of them, or only one that takes a longer recording or doesn't need its text. The instructions and checks below follow your choice.
2. Record it there or choose a file: any sound or video file with at least 3 seconds of speech from one person, talking naturally in a quiet room. For up to 30 seconds, 10 to 20 is best. For a model that takes more, use the longer half of what it takes: that can carry more of the person's accent, though replies can take longer to start. One that's too long for your choice says so, and which models could use it.
3. Agent HQ cuts the silence off both ends, says what would make it better (too short, too loud, too quiet, noisy), and writes down what's said. Correct the text if it's wrong: the voice is made from both. If none of the models you chose need it, you can leave it empty.
4. Name the voice, say whose it is, and confirm that **this person agreed** to it. Your user name and the date are kept with that. The name is shown as you type it, but capitals don't make it a different one: a server can't have both `Ann` and `ann`.

**Where recordings are kept.** On the speech server alone, if it saves its voices (its list of voices says `"saved": true`). Then back up its folder of voices. If it only has them in memory, Agent HQ keeps the recordings in its database and adds the voices again after the server restarts. Once such a server starts saving them, Agent HQ hands its copies over and deletes them. The API never gives out a recording.

**Deleting a voice** deletes it and its recording on the server first. If that fails, it says so and the voice stays listed. Agents that used it go back to the default voice. That goes for every voice on a server that can make them, also one that was added there without Agent HQ. **Removing a server** leaves its voices on it.

## How fast it is

Measured in a virtual machine with 4 virtual CPUs of a generic type, without AVX:

| | Time |
|---|---|
| Transcribe 5.5 seconds of speech, *Fast* | 1.5 s |
| Transcribe 5.5 seconds of speech, *More accurate* | 4.1 s |
| First sound for a short sentence | about 1 s |
| Speak 5.5 seconds of audio | 3.7 s |

More CPUs help. In a virtual machine, so does a CPU type that passes AVX2 through (in Proxmox, `host`). Both models stay loaded, which takes about 1 GB of memory.

## Looked after

hq looks at the built-in server every minute (`AHQ_SPEECH_CHECK_INTERVAL`), and every few seconds while it starts. A missing container is made again, a stopped one is started, one on old settings is recreated, and one that fails three looks in a row is restarted. These looks don't speak, so they cost next to nothing. The full check runs after each start and on **Check now**. The [deploy script](auto-deploy.md) runs it too, and only warns if it fails, since typing still works.

**Remove** deletes the container and asks whether to delete the models too.

| Setting in `.env` | |
|---|---|
| `AHQ_SPEECH_IMAGE` | another image of the built-in speech server (empty: the one tested with this version) |
| `AHQ_SPEECH_CHECK_INTERVAL` | seconds between looks (60) |
| `AHQ_SPEECH_PROXY` | an HTTP proxy to download the models through |

## API

All of these need a sign-in or an API token, like the rest of the API.

| | |
|---|---|
| `POST /api/speech/transcribe` | a recording (form field `file`, up to 25 MB) → `{"text"}`, and `stand_in` with the reason when the built-in server listened in place of the one you chose |
| `GET /ws/speech/listen?rate=24000` | a WebSocket for text while you talk. Send sound as binary messages (16-bit little-endian mono, at 24000 or 16000 samples per second as `rate` says), then `{"type": "stop"}`. You get `{"type": "text", "text"}` with each new piece, and `{"type": "done", "text", "by"}` with all of it or `{"type": "error", "detail"}`. Close it to cancel. It ends after five and a half minutes, or after 10 seconds without sound |
| `PUT /api/speech/live` | `{"server", "model"}` chooses the live model; an empty `server` turns it off |
| `POST /api/speech/say` | `{"text", "voice", "model"}` → sound as it's made: raw PCM, 24 kHz, 16-bit, mono. `X-Voice` says which voice speaks, and `X-Stand-In` why a stock one does (percent-encoded) |
| `GET /api/speech/messages/{id}` | a reply as the parts to speak, and its agent's voice and speech model (`?brief=true` cuts a long one) |
