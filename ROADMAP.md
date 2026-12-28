# After the first preview

The first milestone is a reproducible movie made by someone else on their own Mac. Collect feedback on setup, time to first cut, important moments missed, the usefulness of the OpenShot handoff and any unexpected exposure of private data. Ask for tool versions and an anonymized example before requesting personal footage.

## Next experiments

1. **Action selection on new footage.** Compare adaptive and action sampling on another trip. Check how often the model recognizes a peak, keeps the recovery and reduces editing time. Record inference cost and viewer preference. [Local model support](docs/vision.md) is available in the preview.
2. **A small desktop interface.** Start with dropping folders, choosing duration and seeing progress, resume, MP4 playback and a button to open the editable project. Reuse the CLI and saved job format. Treat links as a separate import feature. Show the destination and transfer before fetching anything.
3. **Mixed-camera timelines.** Add HEIC support, clock corrections and tighter alignment between phone photos and camera recordings. Test against manually synchronized trips.

These are ideas for future releases. The current workflow takes local video files and optional JPEGs. A CLI agent can drive it today. The agent's model may run remotely.
