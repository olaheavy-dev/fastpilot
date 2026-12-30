# FastPilot demo video: viewer notes

The full demo of FastPilot, 2 minutes 16 seconds, with spoken narration. Part of [#20](https://github.com/olaheavy-dev/fastpilot/issues/20); how it was made is in [`docs/demo-video.md`](../../demo-video.md).

![An answer streaming in Chat, with sources](fastpilot-demo.gif)

## How to watch

- **Video:** [download `fastpilot-demo.mp4`](https://github.com/olaheavy-dev/fastpilot/raw/main/docs/assets/demo/fastpilot-demo.mp4) (about 15 MB), then open it. GitHub cannot play it in the page. It has sound.
- **Captions:** [`fastpilot-demo.vtt`](fastpilot-demo.vtt) holds the words of the narration with times (WebVTT, a plain-text caption format). The video has no captions burned in, so they never cover the app. Open the file to read them, or load it as a subtitle track in a video player such as VLC.
- **The GIF above** is 8 seconds from the Chat scene (the answer streaming in), for the README. It has no sound.

## Scene guide

Times are where each scene starts in the final video.

| Time | Scene | What you see |
|------|-------|--------------|
| 0:00 | Open | The live site. Why learning FastAPI feels fragmented, and what FastPilot does. |
| 0:17 | Ask | A question about JWT authentication. The answer streams in. **Sped up** after the narration ends. |
| 0:30 | Sources | The sources under the answer, linking to the pages it used. |
| 0:37 | Follow-up | A vague follow-up ("can I make it expire?") rewritten into a full question. **Sped up** after the narration ends. |
| 0:57 | Corpus | **Explainer (a drawn diagram, not the app):** the four sources, 514 documents, about 4,200 chunks. |
| 1:07 | Retrieval | **Explainer (drawn):** the backend, the two-way search in Qdrant, the Voyage reranker, Gemini. |
| 1:31 | Quality | **Explainer (drawn):** how it is tested on a fixed set of questions. |
| 1:38 | Agent | The Agent plans, writes and runs an endpoint, one step at a time. **Sped up** (about 5.5 times) while it works. |
| 1:55 | Playground | You edit the code, run it, and ask for a fix. |
| 2:00 | Runner | **Explainer (drawn):** how the runner contains a visitor's code. |
| 2:12 | Close | The app again, and the sign-off. |

Every sped-up part has a "Sped up" label on screen. The three explainer scenes and the runner scene are drawn diagrams made for the video. They are not recordings of the app.

## What is real

- The footage is the live site, [fastpilot.olaheavy.dev](https://fastpilot.olaheavy.dev), recorded by a script in a headless browser (one with no visible window) in dark mode on 28 November 2026.
- The questions, answers, sources and Agent run are real output from that day. Nothing in them is mocked. Waits are sped up, never cut or edited.
- The question and the Agent task start with "Demo:", so their traces are easy to find.

## What has changed since the recording

The video shows 28 November 2026. The live site now has a newer corpus (524 documents, 3,121 chunks, since 25 December) and
answers with OpenAI's `gpt-6-luna`, since 28 December. Its backup is now Claude; in the video everything is Gemini.

## What is AI-generated

- **The narration.** It is spoken by Chatterbox's built-in voice ([Chatterbox](https://github.com/resemble-ai/chatterbox), by Resemble AI, MIT licence), run on a laptop. No person's voice was recorded or cloned.
- The video says so on screen in its first 5 seconds and its last 5 seconds.

## Where each number comes from

| In the video | Source |
|--------------|--------|
| 514 documents, about 4,200 chunks | [`docs/scoping.md`](../../scoping.md): "514 documents → 4,232 chunks" in the production collection. |
| "The ten passages" the reranker picks | [`app/config.py`](../../../app/config.py): `rerank_top_k: int = 10`, the final passages sent to the model. |
| Reranking "nearly doubled the score" | [`docs/retrieval-strategy.md`](../../retrieval-strategy.md): the score went from 22 to 43 points, "+21-point jump — nearly doubling the score", in our own comparison of retrieval set-ups. |
| About 95 percent of claims backed by sources | [`docs/evaluation-strategy.md`](../../evaluation-strategy.md): faithfulness 0.952 for the final judge (v3) on a golden set of 12 questions. It is a mean over those 12, and the reference answers were bootstrapped. The tests are run by hand, not in CI. |
