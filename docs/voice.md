# Voice

Talk to agents with the microphone, and have their replies read aloud. It runs on your server's CPU. Nothing goes to a cloud service, and recordings aren't kept.

## Turn it on

On **Settings → Voice**, choose a listening model and press **Turn on voice**. Agent HQ then:

1. pulls the speech server's image ([Speaches](https://github.com/speaches-ai/speaches), MIT; x86 and ARM, about 1 GB to download)
2. creates the container `ahq-speech` on the network hq shares, as `speech`
3. downloads two models into the volume `ahq-speech-models`: [faster-whisper](https://github.com/SYSTRAN/faster-whisper) to listen and [Kokoro](https://huggingface.co/hexgrad/Kokoro-82M) (Apache 2.0) to speak
4. checks that it works, by speaking a sentence, transcribing it and comparing the words

The page shows each stage. It needs Agent HQ's Docker access, like [desktops and workbenches](desktops-and-workbenches.md).

The microphone also needs HTTPS (or `localhost`): browsers don't give it to a page served over plain HTTP. See [Sign-in and HTTPS](deployment.md#sign-in-and-https). Reading aloud works either way.

## Talk

The microphone is next to the paperclip in the message box.

- **Tap** it to start and again to finish, or **hold** it while you talk.
- What you said lands in the message box, so you can check it and press Send. With **Send what I say right away** (Settings → Voice, per browser), it's sent as soon as it's written down. It's never sent by itself when the box already had text in it.
- **Cancel** throws the recording away. One stops by itself after five minutes.
- Your agents' names go along as a hint, so they're spelled the way you spell them.
- Silence gives no text. Whisper makes words up for silence, so voice detection is asked first.

Approvals are never given by voice: a request to run a tool waits for your click, as before.

## Listen

- The **speaker** under a reply reads it from the start. Click again to stop.
- The speaker at the top of a chat (**Read aloud**, per browser) reads new replies as they arrive in the chat you have open, one after another. With **Only the start of long ones** (Settings → Voice, per browser), a long reply is cut at about 600 characters, followed by "The rest is in the chat"; its own speaker button still reads all of it.
- Code blocks and tables are pointed to, not read. Link addresses, a list of sources at the end and Markdown marks are left out.
- A reply is made in parts, short ones first so sound starts early, and up to three ahead of what you hear so there are no gaps.
- If a part fails it's tried once more. If reading stops for any other reason, the chat says why above the message box.
- Starting to talk, or leaving the chat, stops the reading.

## Voices

The **default voice** is on Settings → Voice. Give an agent its own under **Settings → Agents → Voice**; **Hear it** plays a sample. In a huddle, each agent is read in its own voice. A voice the server no longer has falls back to the default. Kokoro has voices for American and British English and several other languages; each reads its own language best.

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

hq looks at the service every minute (`AHQ_SPEECH_CHECK_INTERVAL`), and every few seconds while it starts. A missing container is made again, a stopped one is started, one on old settings is recreated, and one that fails three looks in a row is restarted. These looks don't speak, so they cost next to nothing. The full check runs after each start and on **Check now**. The [deploy script](auto-deploy.md) runs it too, and only warns if it fails, since typing still works.

**Remove** deletes the container and asks whether to delete the models too.

| Setting in `.env` | |
|---|---|
| `AHQ_SPEECH_IMAGE` | another image of the speech server (empty: the one tested with this version) |
| `AHQ_SPEECH_CHECK_INTERVAL` | seconds between looks (60) |
| `AHQ_SPEECH_PROXY` | an HTTP proxy to download the models through |

## API

All of these need a sign-in or an API token, like the rest of the API.

| | |
|---|---|
| `POST /api/speech/transcribe` | a recording (form field `file`, up to 25 MB) → `{"text"}` |
| `POST /api/speech/say` | `{"text", "voice"}` → an MP3 |
| `GET /api/speech/messages/{id}` | a reply as the parts to speak, and its agent's voice (`?brief=true` cuts a long one) |
