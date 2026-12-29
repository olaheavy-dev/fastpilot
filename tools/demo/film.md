# FastPilot film narration

The approved lines of the 3D film ([design](../../docs/superpowers/specs/2026-12-29-fastpilot-film-design.md)), read by
`narrate.py --script tools/demo/film.md --out tools/demo/out/film/audio`. Each sentence is its own paragraph, so the
voice pauses between them and each one gets its own time. Evidence for each claim: the design's "Evidence for each claim".

## 01-question (explainer)

Your app needs to accept large file uploads.

Simple question.

Scattered answer.

## 02-places (explainer)

One docs page shows how to receive the file. <!-- source: fastapi.tiangolo.com/tutorial/request-files/ -->

Another shows how to limit its size. <!-- source: fastapi.tiangolo.com/advanced/request-body-limits/ -->

And saving it piece by piece? <!-- source: no docs page or example has it, FastAPI 86ea601 -->

That's in a GitHub discussion. <!-- source: github.com/fastapi/fastapi/discussions/8209 -->

## 03-library (explainer)

FastPilot puts the docs, example code and GitHub threads into one library, and searches it two ways: by meaning and by keyword. <!-- source: app/services/rag_pipeline.py -->

## 04-answer (explainer)

Ask once, and one answer brings the pieces together. <!-- source: tools/demo/film/live-answer.md -->

The sources sit underneath, so you can check it.

## 05-agent (explainer)

Agent mode writes an example and runs it. <!-- source: app/augmentations/agent_orchestrator.py -->

If something breaks, it reads the error and tries again.

## 06-sealed (explainer)

That code runs sealed in: no network, no keys, and a clean-up after every run. <!-- source: deploy/docker-compose.prod.yml, runner/ -->

## 07-playground (footage)

One click sends it to the Playground. <!-- source: frontend/agent_view.py -->

Change it, run it, and see what happens.

## 08-close (explainer)

FastPilot.

Learn FastAPI, fast.
