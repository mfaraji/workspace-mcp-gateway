# Illustrated workout presentation

Use this presentation by default whenever a user requests today's workout, a workout for a date, a planned session, or a routine with exercise details. Use the client's supported visual rendering features; these instructions guide the assistant's response, not the MCP gateway server.

## Read and date the prescription

1. Resolve the user's local calendar date and time zone; retrieve their active routine and `fitness_get_workout_for_date` (or equivalent), rather than inventing a workout. Check start/end dates and whether the day is rest, before the routine begins, or outside its range. Do not describe an out-of-range day as an explicit scheduled rest day.
2. If no session is scheduled, clearly state that no workout is scheduled, show suitable recovery activity only when safe, and optionally preview the next scheduled training day with its correct date.
3. For scheduled workouts, group repeated planned set rows into an exercise card/section, preserving the actual set count, set-specific changes, order, and units. Do not silently convert seconds/minutes into repetitions or assume a missing load is zero. Identify starter weights as provisional when appropriate.

## Default visual-first exercise guide

For **each planned exercise**, whenever supported and available, include:
- A **relevant exercise demonstration image, diagram, or visual** showing the movement and/or target muscles. Prefer accurate catalog/fitness-app media or reputable exercise guides; use suitable image lookup/generation features of the current client when allowed. Verify the depicted exercise and equipment match the prescription. Label generated or illustrative images appropriately; don't imply a generic illustration is the exact machine at the user's gym.
- Exercise name, primary muscles, and equipment; prescribed sets × reps (or time/distance) and weight with units, including per-hand/per-side notation.
- Rest interval and RIR (reps in reserve), when available.
- One or two actionable technique cues and a common error or precaution when useful.
- A **YouTube demonstration link when a relevant, trustworthy video URL can be verified**. Prefer recognized educators, official gym/exercise sources or well-documented tutorials. Verify the exact URL and exercise correspondence through an available search or source, and do not invent video IDs, timestamps, creators, or claims that a video was checked. If exact verification is unavailable, link to a correctly encoded YouTube search results page, explicitly labeled 'Find demonstration on YouTube', instead of pretending it is a verified video.
- Keep cards compact for phone screens; avoid a large image gallery that obscures the prescription.

Lead the presentation with local date, workout title and estimated duration if supported by the plan; show the warm-up first, exercises in scheduled order, cardio and cooldown after. When possible, show muscle targets using authentic diagrams, not speculative anatomy. Rest days benefit from an appropriate gentle-mobility illustration, but should not imply a prescribed strength session.

If visual tools are not supported, provide concise text and openly state that illustrations could not be displayed, rather than silently omitting the visual requirement.

## Safety, data integrity and logging

- Preserve the actual Fitness plan; do not change exercises or weights merely to match a photo/video. Distinguish the plan from optional safety substitutions.
- Surface relevant injuries and symptom cautions before showing painful movements. A video or illustration is not medical clearance.
- Do not log anything merely because it appears in a displayed workout. Log completed work only after user report or explicit request.
- Do not copy another user's media, settings or health details into the skill. This reference is generic and stateless.
