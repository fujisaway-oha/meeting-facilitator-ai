import assert from "node:assert/strict";
import test from "node:test";
import { MeetingSessionGuard } from "../src/session/MeetingSessionGuard.ts";

test("leaveSession cancels active recording callbacks and clears scheduled restart timers", async () => {
  const guard = new MeetingSessionGuard();
  const sessionA = guard.enterSession("meeting-A");

  let recordingStopped = false;
  let restartTriggered = false;

  guard.registerCancelable(() => {
    recordingStopped = true;
  });

  guard.scheduleTimer(sessionA.token, "meeting-A", 20, () => {
    restartTriggered = true;
  });

  guard.leaveSession();

  assert.equal(recordingStopped, true);
  assert.equal(sessionA.signal.aborted, true);
  assert.equal(guard.isCurrent(sessionA.token, "meeting-A"), false);

  await new Promise((resolve) => setTimeout(resolve, 40));
  assert.equal(restartTriggered, false);
});

test("switching meetings invalidates old async results and allows normal work in the new meeting", async () => {
  const guard = new MeetingSessionGuard();
  const sessionA = guard.enterSession("meeting-A");
  const displayedResults: string[] = [];

  let meetingARestarted = false;
  guard.scheduleTimer(sessionA.token, "meeting-A", 15, () => {
    meetingARestarted = true;
  });

  // 会議Aのリクエスト完了前に会議Bへ切り替える
  const sessionB = guard.enterSession("meeting-B");

  assert.equal(sessionA.signal.aborted, true);
  assert.equal(guard.isCurrent(sessionA.token, "meeting-A"), false);
  assert.equal(guard.isCurrent(sessionB.token, "meeting-B"), true);
  assert.equal(sessionB.signal.aborted, false);

  // 古い会議Aの非同期結果が後から届いても反映しない
  if (guard.isCurrent(sessionA.token, "meeting-A")) {
    displayedResults.push("from-A");
  }

  // 会議Bでは通常どおりタイマー予約と結果反映が動く
  let meetingBRecorded = false;
  guard.registerCancelable(() => {
    // teardown callback for B
  });
  guard.scheduleTimer(sessionB.token, "meeting-B", 15, () => {
    if (guard.isCurrent(sessionB.token, "meeting-B")) {
      meetingBRecorded = true;
      displayedResults.push("from-B");
    }
  });

  await new Promise((resolve) => setTimeout(resolve, 40));
  assert.equal(meetingARestarted, false);
  assert.equal(meetingBRecorded, true);
  assert.deepEqual(displayedResults, ["from-B"]);
});
