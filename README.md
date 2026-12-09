# sala-weather
Bangkok weather and solar schedule feed for Sala

The [live feed](https://pob2527.github.io/sala-weather/weather.json) covers 48 consecutive hours starting with the hour of publication. The publisher tries Open-Meteo, MET Norway and then DWD. MET Norway can supply a fog condition but does not supply visibility in metres.

The clock targets 04:00, 10:00, 16:00 and 22:00 Bangkok time. At the three-hour midpoint it checks the published feed and retries a missing window. A successful recovery keeps the next regular window at its original time.

The clock uses GitHub environment wait timers to start its successor. A separate cron trigger can restart a stopped clock. Both use the same concurrency group. The wait rounds up to the next 30-minute increment and recalculates from Bangkok's next clock boundary each time. GitHub runner queues can add further delay.

The repository environments `forecast-wait-1m`, `forecast-wait-30m`, `forecast-wait-60m`, `forecast-wait-90m`, `forecast-wait-120m`, `forecast-wait-150m` and `forecast-wait-180m` must each have a wait timer equal to the number in its name. The one-minute timer verifies the handoff when starting the clock with the `prime` option. A clock run in the **Waiting** state is expected.

Each deployment checks the SHA-256 of the public JSON against the uploaded forecast. Once per Bangkok calendar month, the publisher commits `forecast-verification.json` after validating a live feed for the current window. The receipt gives the run ID, source and hour count, and keeps the public repository active between code changes.
