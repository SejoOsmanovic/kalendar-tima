# Scale Up Vacation Tracker

A shared team calendar for holidays, company closures and time off. Team members request leave and track decisions. Administrators manage membership, review overlapping absences and approve or decline requests.

## Run locally

Install Docker Engine with Compose or Docker Desktop with Linux containers. From the project directory, copy the example configuration.

```sh
cp .env.example .env
```

In PowerShell, use `Copy-Item .env.example .env`. Generate two separate random values using the first command below. Save them in a password manager and set `SECRET_KEY` and `POSTGRES_PASSWORD` in `.env` before starting the services.

```sh
docker run --rm python:3.12-slim python -c "import secrets; print(secrets.token_urlsafe(48))"
docker compose up -d --build
docker compose logs web
docker compose exec web python manage.py createsuperuser
```

Open the [local app](http://localhost:8000) and sign in with your administrator account. Use **Team** to approve registrations or add members. To reset a password, run `docker compose exec web python manage.py changepassword USERNAME`.

The web service applies migrations at startup. Use `docker compose down` to stop the application and keep its named volumes. The `-v` option deletes those volumes.

## Using the calendar

- Select a date to see each absent member, their job role and the type of leave. Member and role filters persist when you change months.
- Choose **Request time off** and enter dates in your preferred format. The default is MM/DD/YYYY. Choose **My preferences** to switch to DD.MM.YYYY.. Leave **To** blank for a single day. Ranges include weekends, holidays and both endpoints, up to 366 days.
- Select a date and use **Add Sick Day**, **Add Holiday**, or **Other entry** under **Day details** to record leave for selected members or all active accounts. **New entry** also lets you create and color custom entry types.
- Double-click a calendar date to choose the type of entry or time-off request. The form opens with that date selected.
- **Manage holidays** shows the team's scheduled holidays by year. Administrators can edit or remove a holiday for its whole group or one member. Group edits can preserve each member's pay status. Team members can request Days off and Sick Day.
- **Add multiple holidays** assigns a list to selected members or all active team members. Enter one date per line and separate the optional name with a comma or a tab. The save checks for calendar conflicts and keeps equivalent existing holiday entries.
- Approval and calendar entries are saved together. If a member already has an entry on an included date, the entire change is canceled. Only the first decision on a pending request is accepted.
- Archiving an account disables access and withdraws pending requests while preserving calendar entries and decision history.

## Deploy with HTTPS

1. Copy the repository to a Docker host and prepare `.env` as above. On Linux, restrict access with `chmod 600 .env`.
2. Point your domain to the server and open TCP ports 80 and 443 for Caddy and certificate issuance.
3. Set your domain in `.env` as shown below. Keep your existing secrets when upgrading.

```dotenv
DOMAIN=calendar.example.com
ALLOWED_HOSTS=calendar.example.com
HTTPS=1
```

4. Start the services. Create the first administrator if the database is new.

```sh
docker compose --profile https up -d --build
docker compose logs proxy web
docker compose exec web python manage.py createsuperuser
```

Share the HTTPS address with your team. Caddy obtains and renews certificates automatically. PostgreSQL runs on the Docker network and the web port binds to loopback. Set `TIME_ZONE` and run Compose with `up -d` to change the time zone.

## Back up and restore

Create a PostgreSQL custom-format backup. Choose a unique local filename for each backup.

```sh
docker compose exec -T db pg_dump -U kalendar -d kalendar -Fc -f /tmp/kalendar.dump
docker compose cp db:/tmp/kalendar.dump ./kalendar.dump
docker compose exec -T db rm /tmp/kalendar.dump
```

Keep the backup and configuration in a secure location outside the server. Test restoration in a separate Compose project first. The commands below replace the target database contents. Back up its current state and stop the web service before restoring.

```sh
docker compose stop web
docker compose cp ./kalendar.dump db:/tmp/restore.dump
docker compose exec -T db pg_restore --single-transaction --clean --if-exists --no-owner -U kalendar -d kalendar /tmp/restore.dump
docker compose exec -T db rm /tmp/restore.dump
docker compose start web
```

## Google sign-in

Create a Web application client in Google Auth Platform. Add the site's HTTPS origin under Authorized JavaScript origins and configure the Google audience for your team. Set the public client ID as `GOOGLE_CLIENT_ID` in the web service environment and redeploy. The Google button appears on the sign-in and registration pages when the ID is set.

New Google users review or complete the first and last names suggested by Google, select a job role and await administrator approval. Existing password accounts keep their original sign-in method.

## Annual leave balances

Administrators use **Team → Annual leave balance → Edit** on each card to update that allowance for the selected person and year. The first save for a year starts with 5 Days off, 5 Sick days, and 0 Holidays and applies the edited total. Employees use **My balance**. Scoped approvers can view balances of members in their assigned roles.

Members can request **Days off** and **Sick Day**. PTO is selected by default when the corresponding balance covers the requested weekdays. The member's PTO checkbox is disabled when that balance is insufficient. Reviewers can choose the pay status at approval, including when the member has used their allowance. Weekdays marked as PTO use the respective personal allowance, including legacy Vacation entries marked as PTO. Holidays default to PTO when scheduled by an administrator and have their own allowance.

Today and earlier dates are used. Future approved dates are reserved. The schedule total includes unpaid weekdays away. Each calendar year has a separate allowance. Undoing or deleting PTO restores the corresponding balance. Administrators can approve leave beyond the allowance, which shows as a negative remaining balance.

## Slack days off reminders

The **Slack days off reminder** GitHub workflow is scheduled at 17:05 in Europe/Sarajevo on weekdays, with checks at 25 minutes past each hour from 17:00 to 23:00. The bot sends a private summary for the next weekday and follows up for newly approved or manually entered Days off. Each member is listed once per recipient and absence date. Friday covers Monday.

1. In [Slack Your Apps](https://api.slack.com/apps), choose **Create New App → From an app manifest**, select your workspace and use this YAML. Install the app in the workspace, then copy its **Bot User OAuth Token** from **OAuth & Permissions**.

   ```yaml
   display_information:
     name: Scale Up Vacation Tracker
   features:
     bot_user:
       display_name: Scale Up Vacation Tracker
   oauth_config:
     scopes:
       bot:
         - chat:write
         - im:write
   settings:
     token_rotation_enabled: false
   ```

2. Open your own profile in the same Slack workspace and choose **More → Copy member ID**.
3. In the Render web service's **Environment** section, add `SLACK_BOT_TOKEN`, `SLACK_RECIPIENT_ID` and `SLACK_REMINDER_KEY`. Use the bot token, your member ID and a random trigger key, respectively. Generate the key with `python -c "import secrets; print(secrets.token_urlsafe(32))"` and save the environment settings with a deploy.
4. In GitHub under **Settings → Secrets and variables → Actions**, save the same trigger key as a repository secret called `SLACK_REMINDER_KEY`. Use the dashboards for both secrets.
5. Open **Actions → Slack days off reminder → Run workflow**. Confirm that the test message reaches your own Slack DM. Then add the GitHub Actions repository variable `SLACK_REMINDERS_ENABLED` with the value `true` to start scheduled delivery. Delete that variable or set it to `false` to pause the schedule.

The test run uses a fictional absence on the next weekday so you can preview the reminder in your Slack DM. GitHub Actions can start late during busy periods. Failed requests appear in the workflow logs and Slack delivery errors appear in the Render service logs.

Approved members can connect their Slack account in **My preferences → Slack reminders**. Copy the Slack member ID from your profile and confirm the code sent by the bot. Full administrators and team members who opt in to the team overview receive the whole team's Days off. Team leads receive Days off only for the job roles assigned to them in **Approval permissions**. When a role-only subscriber loses approval access, they can explicitly turn on the team overview in their preferences.

The main administrator's reminders stay on for the Slack account configured with `SLACK_RECIPIENT_ID`. If that Slack account is linked in the app, its current access determines which reminders it receives. Other linked members can pause their own reminders in **My preferences**.

## Running checks

```sh
docker compose exec web python manage.py check
docker compose exec web python manage.py test -v 2
```

The tests run against an isolated database. They cover registration, permissions, request privacy, approval, rejection, withdrawal, overlapping absences, calendar filters and custom entry types. To test without Docker, install Django 5.2 and tzdata, set `LOCAL_SQLITE=1` and a temporary `SECRET_KEY`, then run `python manage.py test`. Compose uses PostgreSQL by default.

