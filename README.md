# Weather Agent

A console application, in a single Python file, that sends a professional weather and travel briefing to your Gmail inbox. It fetches live weather from Open-Meteo, asks a Groq LLM for travel guidance, formats a clean table-based email, and sends it through Gmail SMTP at the times you schedule.

## Features

- **No weather API key:** data comes from Open-Meteo (current conditions, hourly forecast, daily summary, air quality).
- **LLM travel guidance:** Groq advises on umbrella, car or bike, clothing, health and safety, best time to travel and practical tips.
- **Model health check:** at startup the agent lists the Groq models your key can access, test-calls them, and uses only the ones that work. If one fails later, the next working model is tried.
- **Built-in fallback:** if Groq is unreachable, a rule-based engine produces the same guidance, so an email still goes out.
- **Professional email:** HTML tables with a muted colour palette and no emojis, plus a plain-text version.
- **Gmail authentication:** SMTP login with a Google App Password, verified at startup. It tries SSL on port 465, then STARTTLS on port 587.
- **Precise scheduler:** a live countdown and a trigger at each scheduled time. A failed run is logged and the scheduler keeps going.
- **Console setup:** the first run asks for the sender, receiver and location, so no code editing is needed.
- **Standard library only:** nothing to install.

## Requirements

- Python 3.9 or newer
- A Gmail account with 2-Step Verification enabled
- A Groq API key (free tier available at console.groq.com)
- Windows only: `pip install tzdata` if the timezone is reported as not found

## Quick start

1. **Create a Gmail App Password.** Your normal Gmail password will not work.
   - Google Account > Security > turn on 2-Step Verification
   - Google Account > Security > App passwords > create one and copy the 16-character code
2. **Get a Groq API key** from the Groq console.
3. **Run the app:**
   ```
   python weather_agent.py
   ```
4. On the first run, answer the setup questions: your Gmail address (sender), the receiver email(s), the location name, and the latitude and longitude.
5. Enter the Groq API key and the Gmail App Password when asked. They are typed hidden and are never saved to disk.
6. The first email is sent immediately, then the app waits for the next scheduled time. Keep the console open.

## Commands

| Command | What it does |
| --- | --- |
| `python weather_agent.py` | Start the scheduler and send one email immediately |
| `python weather_agent.py --now` | Send one email now and exit |
| `python weather_agent.py --preview` | Build the email and save `weather_preview.html` without sending |
| `python weather_agent.py --check` | Run the pre-flight checks only |
| `python weather_agent.py --setup` | Re-run the console setup (sender, receiver, location) |

## Configuration

The defaults are in the config block at the top of `weather_agent.py`:

```python
LOCATION_NAME = "Coimbatore, Tamil Nadu"
LATITUDE = 11.0168
LONGITUDE = 76.9558
TIMEZONE = "Asia/Kolkata"
SCHEDULE_TIMES = ["07:00"]      # 24-hour HH:MM, add more times if needed
SEND_ON_START = True            # send one email immediately at startup
HOURS_AHEAD = 12                # forecast window used for advice and the hourly table
```

The setup wizard saves your values to `weather_agent_config.json`, next to the script. Saved values override the defaults in the code, so edit that file (or run `--setup`) when you change the location, sender or receiver later.

### Environment variables

| Variable | Purpose |
| --- | --- |
| `GROQ_API_KEY` | Groq API key. If missing, you are prompted. |
| `GMAIL_APP_PASSWORD` | Gmail App Password. If missing, you are prompted. |
| `SENDER_EMAIL` | Optional override for the sender address |
| `RECEIVER_EMAILS` | Optional override, comma separated |

Set the two secrets as environment variables if you want to run the agent unattended, for example:

```
export GROQ_API_KEY="gsk_..."
export GMAIL_APP_PASSWORD="abcd efgh ijkl mnop"
```

On Windows PowerShell, use `$env:GROQ_API_KEY = "gsk_..."`.

## How it works

1. **Pre-flight:** validates the configuration, logs in to Gmail, checks the Groq models and makes a test call to Open-Meteo.
2. **Trigger:** the scheduler waits until the next time in `SCHEDULE_TIMES` (in the configured timezone).
3. **Fetch:** current conditions, the next 12 hours, today's summary and air quality are collected into one structured snapshot.
4. **Advise:** the snapshot and derived signals (peak rain chance, wind, UV, best hour) go to the first working Groq model, which returns JSON guidance. Invalid or missing fields are filled from the rule-based engine.
5. **Compose:** the HTML and plain-text email are built from the snapshot and the guidance.
6. **Send:** the message goes out through Gmail SMTP, with up to three attempts.

## Email contents

Summary, travel guidance (umbrella, transport, clothing, best time), current conditions, the next 12 hours in two-hour steps, today at a glance, health and safety notes, and practical notes. The footer names the data source and the model used.

## Troubleshooting

| Problem | Fix |
| --- | --- |
| Configuration problems on start | The sender or receiver is still a placeholder. Run `python weather_agent.py --setup`. |
| Gmail rejected the login | Use a 16-character App Password, not your normal password. Confirm 2-Step Verification is on and the sender matches the account that created the App Password. |
| Email not in the inbox | Check the Spam folder and confirm the receiver address. |
| Location did not change | `weather_agent_config.json` overrides the code defaults. Edit it, delete it, or run `--setup`. |
| Timezone not found (Windows) | `pip install tzdata` |
| Groq unavailable | The agent continues with rule-based guidance. Check the API key and your network access. |
| Network or SMTP blocked | Some networks block ports 465 and 587. Try another network. |

## Security notes

- The Gmail App Password and Groq key are never written to disk by the app. Do not commit them to version control.
- If you publish the project, add `weather_agent_config.json` to `.gitignore`, because it contains your email addresses.
- Revoke an App Password from your Google Account if it is ever exposed.

## Project files

```
weather_agent.py             The whole application
weather_agent_config.json    Saved settings (created by the setup)
weather_preview.html         Email preview (created by --preview)
README.md                    This file
```

## Data sources and notes

- Weather and air quality: Open-Meteo.
- Travel guidance: a Groq-hosted model, with a rule-based fallback.
- The email is an automated summary. Verify critical travel plans with local authorities.
