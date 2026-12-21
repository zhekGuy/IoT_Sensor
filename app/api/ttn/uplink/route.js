// app/api/ttn/uplink/route.js
// TTN uplink webhook -> Neon "sensor_records" table.
import { neon } from "@neondatabase/serverless";
import { timingSafeEqual } from "node:crypto";

export const runtime = "nodejs";

// Allowlist of TTN device IDs, mapped to station IDs (the payload carries
// none). Uplinks from any device not listed here are ignored.
const STATION_IDS = {
  "your-ttn-device-id": "station_001", // replace with your Device ID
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

    const stationId = STATION_IDS[deviceId];

    if (!stationId) {
      // Not my device: acknowledge it, but store nothing
      return Response.json({ success: true, ignored: deviceId });
    }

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
        temp_c, humid_percent, wind_avg_ms, wind_max_ms, wind_dir_degree, noise_dba,
        sensor_value_adc, status_code, status
      )
      VALUES (
        ${stationId}, ${recordedAt},
        ${data.car ?? null}, ${data.motorcycle ?? null}, ${data.bus ?? null},
        ${data.truck ?? null}, ${data.bicycle ?? null},
        ${data.temp_c ?? null}, ${data.humid_percent ?? null},
        ${data.wind_avg_ms ?? null}, ${data.wind_max_ms ?? null},
        ${data.wind_dir_degree ?? null}, ${data.noise_dba ?? null},
        ${data.sensor_value_adc ?? null}, ${data.status_code ?? null},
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
