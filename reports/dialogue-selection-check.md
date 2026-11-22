# Dialogue selection check

S01-E01's first 240 seconds had a positional opening warning. The old selection pipeline multiplied the score of every warned interval by 0.7, then discarded all warned candidates whenever a clean candidate existed. This removed the owner's training conversation even though the generator had already proposed 207.59–249.04 seconds.

The selector now records the source of each zone warning. Position alone gives a proportional score penalty. A stronger, independent opening or ending signal still takes precedence. The selector also recognizes an English opening question followed promptly by an extended explanation containing multiple separated conditional or causal cues. The interval must contain complete speech units and end near the dialogue. The explanation bonus replaces the simpler question bonus for that window.

Replaying the real episode's cached English Whisper words and measured visual/audio signals with the animation profile, active zones, automatic count and 20–60 second bounds produced five selections in both versions.

| Owner reference | Before, best temporal IoU | After, best temporal IoU | Current interval |
| --- | ---: | ---: | --- |
| Training conversation, 207.59–249.02 s | 0 | 0.920 | 205.99–251.00 s |
| Game-master explanation, 727.51–776.67 s | 0.483 | 0.483 | 735.62–759.34 s |

At an IoU threshold of 0.5, one of two references now matches. The game-master draft begins with a reaction asking what the speaker means and ends before the reference explanation finishes. The metric measures temporal overlap. Independent editorial acceptance remains open.

An exploratory broader single-keyword bonus favored unrelated dialogue and displaced the game-master interval. Stacking bonuses for the same question also displaced it. The retained rule requires more evidence and awards a single bonus. This episode informed those choices, which makes it a development example.

For a held-out regression check, the old and new selectors ran on the cached signals of four separately generated ten-second recordings using their original clip settings. Interview, action, broadcast and animation retained exactly the same two, one, one and zero intervals, respectively. These short fixtures check stability only. The focused structure and selection suites passed 54 tests and four subtests, including a new independent safety-instruction dialogue fixture and positional-warning competition.
