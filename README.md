# sala-weather
Bangkok weather and solar schedule feed for Sala

The hourly check compares weather values for matching hours and solar times for matching dates. The run summary explains each decision. A changed source or provider issue time also triggers publication. If the predictions agree, the existing file stays live until fewer than 12 hours remain or the world needs a newer solar calendar. Such a publication is labeled “Coverage extended” in the summary and in the feed's `publication_reason`.

The [live feed](https://pob2527.github.io/sala-weather/weather.json) covers 48 consecutive hours starting with the hour of publication. The publisher tries Open-Meteo, MET Norway and then DWD. MET Norway can supply a fog condition but does not supply visibility in metres.

The clock requests a new Bangkok forecast each hour. An already published, valid forecast for that hour suppresses duplicate downloads. One successful Open-Meteo request covers the entire feed for all instances, for about 24 requests per day. If all three sources fail, Pages keeps serving the previous forecast and the publisher tries again in the third hourly window after the failure. Provider-specific backoff can last longer.

The clock uses GitHub environment wait timers to start its successor. An hourly cron trigger can restart a stopped clock. Both use the same concurrency group. The wait rounds up to the next 30-minute increment and recalculates from Bangkok's next hourly boundary each time. GitHub runner queues can add further delay.

The repository environments `forecast-wait-1m`, `forecast-wait-30m` and `forecast-wait-60m` must each have a wait timer equal to the number in its name. The one-minute timer verifies the handoff when starting the clock with the `prime` option. A clock run in the **Waiting** state is expected.

Each deployment checks the SHA-256 of the public JSON against the uploaded forecast. Once per Bangkok calendar month, the publisher commits `forecast-verification.json` after validating a live feed for the current window. The receipt gives the run ID, source and hour count, and keeps the public repository active between code changes.
