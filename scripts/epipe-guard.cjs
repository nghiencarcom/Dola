"use strict";

function exitOnBrokenPipe(error) {
  if (error?.code === "EPIPE") process.exit(0);
}

process.stdout.on("error", exitOnBrokenPipe);
process.stderr.on("error", exitOnBrokenPipe);
