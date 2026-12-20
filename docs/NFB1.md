# Buffer preview and snapshots

Start the firmware's **Camera Replay** mode (24) on a test board. Enter the board IP in the NeuroFlap tab and select **Buffers…**. The viewer queries the board independently of the scalar connection. Choose a published port, set the maximum FPS (Native removes the cap), then select **Preview** or **Snapshot**. Only **Save frame…** writes a payload to disk. Stop preview first to save its last frame.

The original JPEG source can be streamed with the decoder stopped. The gray port requires the decoder to be running. Original gray downloads contain a 16-byte header and packed pixels. Select JPEG to have the board encode selected gray frames, with quality from 1 to 100. The decoder can also run with the viewer closed.

## Wire format

Use one TCP connection to port 8091 per request. Closing the connection ends a subscription. There is one active client. Use a trusted LAN. The channel has no authentication or encryption. NFv4 UDP telemetry remains independent. Source slot numbers are valid for this boot only.

All integers are unsigned little-endian. Python struct notation follows the code in `buffer_protocol.py`.

- Request `<4sBBHBBH` carries magic NFB1, operation (0 catalog, 1 latest, 2 snapshot), encoding (0 identity, 1 JPEG), task ID, slot, quality and maximum FPS.
- Reply `<4sBB2xIIQ` carries magic NFB1, kind (0 end, 1 port, 2 frame, 3 error), actual encoding, two reserved bytes, payload length, sequence and source sampling time in microseconds. Read exactly the advertised number of bytes. Discard any incomplete frame.
- Each catalog port starts with `<HBxI` for task ID, slot, reserved byte and capacity, then three null-terminated UTF-8 strings for task name, semantic and format. Catalog ends with kind 0. An error carries a text message and ends the session.
- A frame contains one complete payload. Identity preserves the entire source payload. Format `nf/gray8` starts with `<HH12x` for width, height and padding, followed by one luminance byte per pixel, row major. JPEG encoding produces a single-component JPEG. Unknown formats can be saved as binary data.
- Latest skips repeats and samples after rate limiting. TCP can add latency under congestion. Snapshot returns one current frame and closes. A stalled transfer or inactive source can end the connection.

Run `python tools/check_camera_replay.py BOARD_IP` with the viewer closed for an in-memory image and throughput check using the fixed QVGA replay sample.
