/**
 * ,---------,       ____  _ __
 * |  ,-^-,  |      / __ )(_) /_______________ _____  ___
 * | (  O  ) |     / __  / / __/ ___/ ___/ __ `/_  / / _ \
 * | / ,--´  |    / /_/ / / /_/ /__/ /  / /_/ / / /_/  __/
 *    +------`   /_____/_/\__/\___/_/   \__,_/ /___/\___/
 *
 * Crazyflie control firmware
 *
 * Copyright (C) 2026 Bitcraze AB
 *
 * This program is free software: you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation, in version 3.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
 * GNU General Public License for more details.
 *
 * You should have received a copy of the GNU General Public License
 * along with this program. If not, see <http://www.gnu.org/licenses/>.
 *
 * jukebox.c - Music player using motor beeps
 */

#include "app.h"
#include "FreeRTOS.h"
#include "task.h"

#include "debug.h"
#include "motors.h"
#include "platform.h"
#include "system.h"
#include "app_channel.h"
#include "stabilizer.h"
#include "watchdog.h"
#include "usec_time.h"

#define DEBUG_MODULE "JUKEBOX"

// Maximum number of music events we can store
#define MAX_MUSIC_EVENTS 5000

// Event types
typedef enum {
  NOTE_ON,
  NOTE_OFF
} EventType;

// Music event structure
typedef struct {
  uint16_t delta_ms;    // Time since last event
  uint8_t motor;        // Motor ID (0-3 for M1-M4)
  EventType event;      // NOTE_ON or NOTE_OFF
  uint16_t frequency;   // Frequency in Hz (0 for NOTE_OFF)
} __attribute__((packed)) MusicEvent;

// Appchannel packet types
typedef enum {
  PKT_START_UPLOAD,     // Start uploading a new sequence
  PKT_EVENT_DATA,       // Music event data
  PKT_END_UPLOAD,       // Finish upload (wait for PKT_START_PLAYBACK)
  PKT_START_PLAYBACK,   // Trigger playback of uploaded sequence
  PKT_UPLOAD_ACK,       // Sent by drone to confirm upload received
  PKT_RESYNC,           // Sync pulse from host to align timing across drones
} PacketType;

// Packet structures for appchannel communication
typedef struct {
  uint8_t type;         // PacketType
  uint16_t total_events; // Total number of events that will be sent
} __attribute__((packed)) StartUploadPacket;

typedef struct {
  uint8_t type;         // PacketType (PKT_EVENT_DATA)
  MusicEvent event;     // The music event
} __attribute__((packed)) EventDataPacket;

typedef struct {
  uint8_t type;         // PacketType (PKT_END_UPLOAD)
} __attribute__((packed)) EndUploadPacket;

typedef struct {
  uint8_t type;        // PKT_RESYNC
  uint32_t host_us;    // Host microseconds since t0 (with latency compensation)
} __attribute__((packed)) ResyncPacket;

// Global buffer for uploaded music events
static MusicEvent musicSequence[MAX_MUSIC_EVENTS];
static size_t musicEventCount = 0;

// Watchdog feeder task
static TaskHandle_t watchdogFeederHandle = NULL;
static volatile bool watchdogFeederRunning = false;

void watchdogFeederTask(void* arg)
{
  while (watchdogFeederRunning) {
    watchdogReset();
    vTaskDelay(M2T(50));
  }
  watchdogFeederHandle = NULL;
  vTaskDelete(NULL);
}

// The note playing on each motor (0 when silent), and when it started.
static uint16_t motorFrequency[NBR_OF_MOTORS];
static uint32_t motorNoteStart[NBR_OF_MOTORS];
static uint32_t notesStarted = 0;

// Play the notes of the motors on one timer.
//
// motorsBeep() sets the pitch of a note through the period of the motor's
// timer, and the duty (period / 20) through the motor's own compare. Motors
// can share a timer: on the Crazyflie 2.x, M1, M2 and M3 all run on TIM2. So
// the motors on one timer play one pitch, and when one of them stops,
// motorsBeep() puts the timer back to its flight period while the others
// still have a compare for a note period, far above it: those motors then run
// at full thrust. The motors on a timer are therefore set together: at the
// pitch of the last note started that still plays, each at the same duty, and
// the timer goes back to flight only once all of them are silent.
static void playTimer(const MotorPerifDef** motorMap, const TIM_TypeDef* tim)
{
  int latest = -1;
  for (int m = 0; m < NBR_OF_MOTORS; m++) {
    if (motorMap[m]->tim == tim && motorFrequency[m] > 0 &&
        (latest < 0 || motorNoteStart[m] > motorNoteStart[latest])) {
      latest = m;
    }
  }

  for (int m = 0; m < NBR_OF_MOTORS; m++) {
    if (motorMap[m]->tim != tim) {
      continue;
    }
    if (latest < 0) {
      motorsBeep(m, false, 0, 0);
    } else {
      uint16_t frequency = motorFrequency[latest];
      uint16_t ratio = motorFrequency[m] > 0 ? (MOTORS_TIM_BEEP_CLK_FREQ / frequency) / 20 : 0;
      motorsBeep(m, true, frequency, ratio);
    }
  }
}

// Start a note on a motor, or stop it with frequency 0 (non-blocking)
void setMotorFrequency(uint8_t motorIndex, uint16_t frequency)
{
  if (motorIndex >= NBR_OF_MOTORS) {
    return;
  }
  motorFrequency[motorIndex] = frequency;
  if (frequency > 0) {
    motorNoteStart[motorIndex] = ++notesStarted;
  }

  const MotorPerifDef** motorMap = platformConfigGetMotorMapping();
  playTimer(motorMap, motorMap[motorIndex]->tim);
}

// Stop the notes of all motors, and give their timers back to flight
static void stopAllMotors(void)
{
  for (int m = 0; m < NBR_OF_MOTORS; m++) {
    motorFrequency[m] = 0;
  }
  const MotorPerifDef** motorMap = platformConfigGetMotorMapping();
  for (int m = 0; m < NBR_OF_MOTORS; m++) {
    playTimer(motorMap, motorMap[m]->tim);
  }
}

// Play the music sequence, synchronized to the host via usecTimestamp.
void playSequence(const MusicEvent* sequence, size_t length)
{
  // Suspend both stabilizer and rate supervisor tasks to prevent interference
  if (stabilizerTaskHandle != NULL) {
    vTaskSuspend(stabilizerTaskHandle);
  }

  if (rateSupervisorTaskHandle != NULL) {
    vTaskSuspend(rateSupervisorTaskHandle);
  }

  // Start watchdog feeder at lowest priority so it never preempts playback
  watchdogFeederRunning = true;
  xTaskCreate(watchdogFeederTask, "wdgFeeder", configMINIMAL_STACK_SIZE, NULL, tskIDLE_PRIORITY + 1, &watchdogFeederHandle);

  // time_offset_us maps local usecTimestamp() to host time:
  //   host_time_us = usecTimestamp() + time_offset_us
  // Updated on each resync packet. Initially 0 (host resets drone timer before start).
  int64_t time_offset_us = 0;
  int64_t event_target_us = 0;

  for (size_t i = 0; i < length; i++) {
    const MusicEvent* event = &sequence[i];

    // Advance absolute target time and sleep until then
    if (event->delta_ms > 0) {
      event_target_us += (int64_t)event->delta_ms * 1000;

      uint8_t syncBuffer[APPCHANNEL_MTU];

      while (true) {
        int64_t now_us = time_offset_us + (int64_t)usecTimestamp();
        if (now_us >= event_target_us) break;

        int64_t remaining_us = event_target_us - now_us;
        int timeout_ms = (int)(remaining_us / 1000);
        if (timeout_ms < 1) timeout_ms = 1;

        size_t len = appchannelReceiveDataPacket(syncBuffer, sizeof(syncBuffer), timeout_ms);
        if (len >= sizeof(ResyncPacket) && syncBuffer[0] == PKT_RESYNC) {
          ResyncPacket* resync = (ResyncPacket*)syncBuffer;
          time_offset_us = (int64_t)resync->host_us - (int64_t)usecTimestamp();
          DEBUG_PRINT("RESYNC: time_offset_us=%lld\n", (long long)time_offset_us);
        }
      }
    }

    // Process event
    if (event->event == NOTE_ON) {
      setMotorFrequency(event->motor, event->frequency);
    } else {
      setMotorFrequency(event->motor, 0);
    }
  }

  // A note still playing at the end would keep its motor, and its timer,
  // in note mode once the stabilizer runs again
  stopAllMotors();

  // Stop watchdog feeder
  watchdogFeederRunning = false;
  // Wait for it to finish (it checks every 50ms)
  vTaskDelay(M2T(60));
  watchdogReset();

  // Resume stabilizer first, then rate supervisor (reverse order of suspension)
  if (stabilizerTaskHandle != NULL) {
    vTaskResume(stabilizerTaskHandle);
  }

  // Small delay to let stabilizer task run before rate supervisor checks it
  vTaskDelay(M2T(10));
  watchdogReset();

  if (rateSupervisorTaskHandle != NULL) {
    vTaskResume(rateSupervisorTaskHandle);
  }
}

// Handle incoming appchannel packets to upload music sequence
void receiveAndPlayMusic()
{
  uint8_t buffer[APPCHANNEL_MTU];

  DEBUG_PRINT("Waiting for music upload via appchannel...\n");

  // Set when a START_UPLOAD arrived while waiting for START_PLAYBACK: it is
  // still in the buffer, and starts the next upload.
  bool startUploadReceived = false;
  size_t len = 0;

  while (1) {
    // Wait for START_UPLOAD packet
    if (!startUploadReceived) {
      len = appchannelReceiveDataPacket(buffer, sizeof(buffer), APPCHANNEL_WAIT_FOREVER);
    }
    startUploadReceived = false;

    if (len == 0) {
      DEBUG_PRINT("ERROR: No data received\n");
      continue;
    }

    StartUploadPacket* startPkt = (StartUploadPacket*)buffer;
    if (startPkt->type == PKT_RESYNC) {
      continue;  // Ignore stale sync pulses from previous playback
    }
    if (startPkt->type != PKT_START_UPLOAD) {
      DEBUG_PRINT("WARNING: Expected START_UPLOAD, got type %d. Ignoring.\n", startPkt->type);
      continue;
    }

    DEBUG_PRINT("Starting upload: expecting %u events\n", startPkt->total_events);

    // Reset buffer
    musicEventCount = 0;

    // Receive events
    bool uploadComplete = false;
    while (!uploadComplete) {
      len = appchannelReceiveDataPacket(buffer, sizeof(buffer), APPCHANNEL_WAIT_FOREVER);

      if (len == 0) {
        DEBUG_PRINT("ERROR: No data received\n");
        break;
      }

      uint8_t pktType = buffer[0];

      if (pktType == PKT_EVENT_DATA) {
        if (musicEventCount < MAX_MUSIC_EVENTS) {
          EventDataPacket* eventPkt = (EventDataPacket*)buffer;
          musicSequence[musicEventCount] = eventPkt->event;
          musicEventCount++;

          if (musicEventCount % 50 == 0) {
            DEBUG_PRINT("Received %u events...\n", musicEventCount);
          }

          if (musicEventCount == MAX_MUSIC_EVENTS) {
            DEBUG_PRINT("WARNING: Event buffer full at %u events, discarding remaining\n", musicEventCount);
          }
        }
        // else: buffer full, discard event but keep reading until END_UPLOAD
      }
      else if (pktType == PKT_END_UPLOAD) {
        DEBUG_PRINT("Upload complete: %u events received\n", musicEventCount);
        // Send ACK back to host
        uint8_t ack = PKT_UPLOAD_ACK;
        appchannelSendDataPacket(&ack, sizeof(ack));
        uploadComplete = true;
      }
      else {
        DEBUG_PRINT("ERROR: Unknown packet type %d\n", pktType);
        break;
      }
    }

    // Wait for PKT_START_PLAYBACK
    if (musicEventCount > 0) {
      DEBUG_PRINT("Waiting for START_PLAYBACK command...\n");
      while (1) {
        len = appchannelReceiveDataPacket(buffer, sizeof(buffer), APPCHANNEL_WAIT_FOREVER);
        if (len > 0 && buffer[0] == PKT_START_PLAYBACK) {
          DEBUG_PRINT("Starting playback!\n");
          playSequence(musicSequence, musicEventCount);
          DEBUG_PRINT("Playback finished!\n");
          break;
        }
        // The host gave up on this sequence and uploads another one
        if (len > 0 && buffer[0] == PKT_START_UPLOAD) {
          DEBUG_PRINT("New upload instead of START_PLAYBACK, dropping the uploaded sequence\n");
          startUploadReceived = true;
          break;
        }
      }
    } else {
      DEBUG_PRINT("WARNING: No events to play\n");
    }

    // Ready for next upload
    DEBUG_PRINT("\nReady for next song upload.\n");
  }
}

void appMain()
{
  DEBUG_PRINT("Jukebox app started!\n");
  DEBUG_PRINT("sizeof(MusicEvent) = %u\n", sizeof(MusicEvent));
  DEBUG_PRINT("sizeof(EventDataPacket) = %u\n", sizeof(EventDataPacket));

  // Wait for system to be fully initialized (motors, sensors, etc.)
  systemWaitStart();
  DEBUG_PRINT("System ready!\n");

  // Main loop: receive and play music sequences from appchannel
  receiveAndPlayMusic();
}
