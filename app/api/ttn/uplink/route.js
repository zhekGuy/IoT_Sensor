import { neon } from "@neondatabase/serverless";
import { timingSafeEqual } from "node:crypto";

export const runtime = "nodejs";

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
      return Response.json(
        { error: "Unauthorized" },
        { status: 401 }
      );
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

    const sql = neon(process.env.DATABASE_URL);
    
    await sql`
      INSERT INTO sound_readings
      (
        device_id,
        sound_level_dBA,
        encoded_value,
        payload_hex,
        payload_binary,
        received_at
      )
      VALUES (
        ${deviceId},
        ${data.sound_level_dBA ?? null},
        ${data.encoded_value ?? null},
        ${data.payload_hex ?? null},
        ${data.payload_binary ?? null},
        ${body.received_at ?? new Date().toISOString()}
      )
    `;
    
    return Response.json({
      success: true,
      message: "Sound data stored successfully",
      device_id: deviceId,
      sound_level_dBA: data.sound_level_dBA
    });

  } catch (error) {
    console.error("TTN uplink error:", error);

    return Response.json(
      { error: "Failed to process uplink" },
      { status: 500 }
    );
  }
}
