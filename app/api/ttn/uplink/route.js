// app/api/ttn/uplink/route.js
// TTN uplink webhook -> Neon "sensor_records" table.
import { neon } from "@neondatabase/serverless";
import { timingSafeEqual } from "node:crypto";

export const runtime = "nodejs";

// The 30-byte payload carries no station ID, so it is derived from the TTN
// device ID. TTN device IDs cannot contain "_", so map them here to match
// STATION_ID on the Pi. Unlisted devices are stored under their TTN ID.
const STATION_IDS = {
  // "your-ttn-device-id": "station_001",
};

export async function POST(request) {
  try {
    const auth = request.headers.get("authorization") || "";
    const expectedUser = process.env.TTN_WEBHOOK_USERNAME;
    const expectedPass = process.env.TTN_WEBHOOK_PASSWORD;

    if (!expectedUser || !expectedPass) {
      return Response.json(
        { error: "Server authentication not configured" },
        { status: 500 }
      );
    }

    const expected = Buffer.from(`${expectedUser}:${expectedPass}`);
    const supplied = Buffer.from(
      auth.startsWith("Basic ") ? auth.slice(6) : "",
      "base64"
    );

    if (
      supplied.length !== expected.length ||
      !timingSafeEqual(supplied, expected)
    ) {
      return Response.json({ error: "Unauthorized" }, { status: 401 });
    }

    const body = await request.json();
    const deviceId = body.end_device_ids?.device_id;
    const data = body.uplink_message?.decoded_payload;

    if (!deviceId || !data) {
      return Response.json(
        { error: "Missing device ID or decoded payload" },
        { status: 400 }
      );
    }

    const stationId = STATION_IDS[deviceId] ?? deviceId;

    // The payload has no timestamp either: use the time TTN received it.
    const recordedAt =
      body.uplink_message.received_at ??
      body.received_at ??
      new Date().toISOString();

    const sql = neon(process.env.DATABASE_URL);

    await sql`
      INSERT INTO sensor_records
      (
        station_id, recorded_at,
        car, motorcycle, bus, truck, bicycle,
        temp, humid, wind_avg, wind_max, wind_dir, dba,
        sensor_value, status_code, status
      )
      VALUES (
        ${stationId}, ${recordedAt},
        ${data.car ?? null}, ${data.motorcycle ?? null}, ${data.bus ?? null},
        ${data.truck ?? null}, ${data.bicycle ?? null},
        ${data.temp ?? null}, ${data.humid ?? null},
        ${data.wind_avg ?? null}, ${data.wind_max ?? null},
        ${data.wind_dir ?? null}, ${data.dba ?? null},
        ${data.sensor_value ?? null}, ${data.status_code ?? null},
        ${data.status ?? null}
      )
      ON CONFLICT DO NOTHING
    `;

    return Response.json({
      success: true,
      message: "Sensor record stored successfully",
      station_id: stationId,
      recorded_at: recordedAt,
    });
  } catch (error) {
    console.error("TTN uplink error:", error);

    return Response.json(
      { error: "Failed to process uplink" },
      { status: 500 }
    );
  }
}
