function decodeUplink(input) {
  var b = input.bytes;

  if (!b || b.length !== 30) {
    return { errors: ["Expected 30 bytes, got " + (b ? b.length : 0)] };
  }

  if (b[0] !== 1) {
    return { errors: ["Unsupported payload version " + b[0]] };
  }

  function u16(o) {
    return ((b[o] << 8) | b[o + 1]) >>> 0;
  }

  function measurement(o) {
    var v = u16(o);
    return v === 0xFFFF ? null : v / 10;
  }

  function temperature(o) {
    var v = u16(o);
    if (v === 0x8000) return null;
    if (v & 0x8000) v -= 65536;
    return v / 10;
  }

  var statusMap = {
    0: "FORCE_SIGNAL",
    1: "HIGH_POLLUTION",
    2: "LOW_POLLUTION",
    3: "FRESH_AIR",
    4: "UNKNOWN"
  };

  var statusCode = b[29] === 0xFF ? null : b[29];

  return {
    data: {
      car: u16(5),
      motorcycle: u16(7),
      bus: u16(9),
      truck: u16(11),
      bicycle: u16(13),
      temp_c: temperature(15),
      humid_percent: measurement(17),
      wind_avg_ms: measurement(19),
      wind_max_ms: measurement(21),
      wind_dir_degree: measurement(23),
      noise_dba: measurement(25),
      sensor_value_adc: measurement(27),
      status_code: statusCode,
      status: statusCode === null ? null : (statusMap[statusCode] || "UNKNOWN")
    }
  };
}