# Buffer preview, snapshots and recording

Start the firmware's **Camera Replay** mode (24) on a test board. Enter the board IP in the NeuroFlap tab and select **Buffers…**. The viewer queries the board independently of the scalar connection. Choose a published port, set the maximum FPS (Native removes the cap), then select **Preview** or **Snapshot**. Only **Save frame…** writes a payload to disk. Stop preview first to save its last frame.

Preview FPS counts complete frames received over the last three seconds, including stalls. It resets on reconnection. The frame number and timestamp come from the source.

The original JPEG source can be streamed with the decoder stopped. The gray port requires the decoder to be running. Original gray downloads contain a 16-byte header and packed pixels. Select JPEG to have the board encode selected gray frames, with quality from 1 to 100. The decoder can also run with the viewer closed.

## Image orientation

**↶ 90°**, **↷ 90°**, **Flip H** and **Flip V** act on the current screen
orientation. **Reset** returns to the source orientation. These operations
affect preview and video only. **Save frame…** preserves the received bytes.

The dot marks the original top-left pixel. X follows the first row toward
increasing column numbers. Y follows the first column toward increasing row
numbers. The labels stay upright. **Axes** defaults to **X + Y**. Choose
**X only** for the first-row direction or **Off** for an unmarked recording.

| Operation from reset | Source origin in the view | X | Y |
|---|---|---|---|
| None | Top left | → | ↓ |
| Rotate right | Top right | ↓ | ← |
| Flip H | Top right | ← | ↓ |
| Flip V | Bottom left | → | ↑ |

Hover over the image to read the source pixel (x, y) and its zero-based
row-major index. For original `nf/gray8`, the payload byte offset is
`16 + y * source_width + x`. For JPEG this index describes decoded pixels.
A compressed JPEG stream has no corresponding fixed byte offset.

## Record a video

1. Start **Preview** on an image source. Set the direction and axes before recording.
2. Select **Record…** and choose an MP4 file. Orientation and axis controls
   stay locked until the file is finalized.
3. Use **Stop recording** to keep watching. **Stop preview** or closing the
   viewer also finishes the file. Binary ports and one-shot snapshots have
   no recording option.

Monitor uses PyAV and H.264 on the PC. The MP4 contains the transformed image
at its native pixel scale with any axes drawn in a narrow additional margin.
An odd dimension gains a padding pixel for 4:2:0 encoding. Window size, pointer
readouts and controls are excluded. The MP4 comment holds JSON with source
name, received format, original dimensions, X and Y unit vectors in screen
coordinates, border width, number of axes and the first source timestamp in
microseconds. Video encoding is lossy. Use **Save frame…** for exact bytes.

The recorder timestamps received frames from the board clock. A gap holds the
last frame until the next timestamp. It cannot recover missing samples. If the
eight-frame encoder queue fills, the viewer keeps receiving and counts encoder
drops separately. Monitor writes to a temporary file in the destination folder
and replaces the selected file only after encoding finishes.

Short interruptions keep the recording open for the same port. At recording
start and before resuming, Monitor checks the board's boot sequence through
`GET /api/boot/state` when available. A changed sequence, backwards sample
clock or changed source dimensions ends the file. Preview can continue. If
the web endpoint is unavailable, a restart is detectable only if the sample
clock goes backwards. The preview does not poll the boot endpoint.

## Wire format

Use one TCP connection to port 8091 per request. Closing the connection ends a subscription. There is one active client. Use a trusted LAN. The channel has no authentication or encryption. NFv4 UDP telemetry remains independent. Source slot numbers are valid for this boot only.

All integers are unsigned little-endian. Python struct notation follows the code in `buffer_protocol.py`.

- Request `<4sBBHBBH` carries magic NFB1, operation (0 catalog, 1 latest, 2 snapshot), encoding (0 identity, 1 JPEG), task ID, slot, quality and maximum FPS.
- Reply `<4sBB2xIIQ` carries magic NFB1, kind (0 end, 1 port, 2 frame, 3 error), actual encoding, two reserved bytes, payload length, sequence and source sampling time in microseconds. Read exactly the advertised number of bytes. Discard any incomplete frame.
- Each catalog port starts with `<HBxI` for task ID, slot, reserved byte and capacity, then three null-terminated UTF-8 strings for task name, semantic and format. Catalog ends with kind 0. An error carries a text message and ends the session.
- A frame contains one complete payload. Identity preserves the entire source payload. Format `nf/gray8` starts with `<HH12x` for width, height and padding, followed by one luminance byte per pixel, row major. JPEG encoding produces a single-component JPEG. Unknown formats can be saved as binary data.
- Latest skips repeats and samples after rate limiting. TCP can add latency under congestion. Snapshot returns one current frame and closes. A stalled transfer or inactive source can end the connection.

Run `python tools/check_camera_replay.py BOARD_IP` with the viewer closed for an in-memory image and throughput check using the fixed QVGA replay sample.

## Interrupted previews

Preview stays active across a dropped connection, a timeout, or a temporarily stopped source. The viewer clears the stale image, waits 0.5 seconds, and doubles the delay up to 5 seconds until it receives a frame. It refreshes the catalog before resubscribing and matches the task ID, semantic and format, so a changed slot after reboot cannot silently switch streams. The original encoding, quality and FPS settings are retained.

**Stop preview** and closing the viewer cancel pending retries. Manual catalog refresh and Snapshot are one-shot requests. A malformed stream or an unsupported request ends preview and shows the error.
