
import { neon } from "@neondatabase/serverless";
import { timingSafeEqual } from "node:crypto";

export async function POST(request) {
  try {
    // Check TTN webhook authentication
    const auth = request.headers.get("authorization") || "";
    const expectedUser = process.env.TTN_WEBHOOK_USERNAME;
    const expectedPass = process.env.TTN_WEBHOOK_PASSWORD;

    if (!expectedUser || !expectedPass) {
      return Response.json(
        { error: "Server authentication not configured" },
        { status: 500 }
      );
    }

    const expected = Buffer.from(
      `${expectedUser}:${expectedPass}`
    );

    const supplied = Buffer.from(
      auth.startsWith("Basic ")
        ? auth.slice(6)
        : "",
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

    // Read decoded TTN message
    const body = await request.json();

    const deviceId =
      body.end_device_ids?.device_id;

    const data =
      body.uplink_message?.decoded_payload;

    if (!deviceId || !data) {
      return Response.json(
        { error: "Missing device ID or decoded payload" },
        { status: 400 }
      );
    }

    // Connect to Neon
    const sql = neon(process.env.DATABASE_URL);

    // Store sensor readings
    await sql`
      INSERT INTO sensor_readings
      (device_id, temperature, humidity, battery, received_at)
      VALUES (
        ${deviceId},
        ${data.temperature ?? null},
        ${data.humidity ?? null},
        ${data.battery ?? null},
        ${body.received_at ?? new Date().toISOString()}
      )
    `;

    return Response.json({
      success: true,
      message: "Sensor data stored",
      device_id: deviceId
    });

  } catch (error) {
    console.error("TTN uplink error:", error);

    return Response.json(
      { error: "Failed to process uplink" },
      { status: 500 }
    );
  }
}
