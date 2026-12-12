# Gmail delivery through Google Apps Script

Use this HTTPS bridge to deliver signup codes from a Render Free API without
owning a domain. The Apps Script web app sends mail from the Google account
that deploys it. Consumer Gmail accounts have daily sending quotas; see
[Google Apps Script quotas](https://developers.google.com/apps-script/guides/services/quotas).

## 1. Add the bridge code

Replace the default content in `Code.gs` with this code:

```javascript
function doPost(e) {
  let data;
  try {
    data = JSON.parse(e.postData.contents);
  } catch (_error) {
    return jsonResponse({ accepted: false });
  }

  const expectedToken = PropertiesService.getScriptProperties()
    .getProperty("BRIDGE_TOKEN");
  if (!expectedToken || !constantTimeEqual(data.bridge_token, expectedToken)) {
    return jsonResponse({ accepted: false });
  }

  const to = typeof data.to === "string" ? data.to.trim() : "";
  const subject = typeof data.subject === "string" ? data.subject.trim() : "";
  const body = typeof data.body === "string" ? data.body : "";
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(to) ||
      subject.length === 0 || subject.length > 200 ||
      body.length === 0 || body.length > 20000) {
    return jsonResponse({ accepted: false });
  }

  try {
    MailApp.sendEmail({
      to: to,
      subject: subject,
      body: body,
      name: "Agent Operations"
    });
    return jsonResponse({ accepted: true });
  } catch (_error) {
    return jsonResponse({ accepted: false });
  }
}

function constantTimeEqual(received, expected) {
  if (typeof received !== "string" || typeof expected !== "string") {
    return false;
  }
  let difference = received.length ^ expected.length;
  const length = Math.max(received.length, expected.length);
  for (let i = 0; i < length; i++) {
    difference |= (received.charCodeAt(i) || 0) ^ (expected.charCodeAt(i) || 0);
  }
  return difference === 0;
}

function jsonResponse(value) {
  return ContentService.createTextOutput(JSON.stringify(value))
    .setMimeType(ContentService.MimeType.JSON);
}
```

## 2. Add a shared secret

Generate a separate long random token. Do not reuse `DASHBOARD_OTP_SECRET`.
In Apps Script, open **Project Settings** (gear icon), add a Script Property named
`BRIDGE_TOKEN`, and paste the generated token as its value. Later, add the same
token in Render as `NOTIFICATION_EMAIL_API_TOKEN`. Keep it out of source control.

## 3. Deploy the web app

Choose **Deploy → New deployment → Web app**. Set **Execute as** to your Google
account and **Who has access** to **Anyone**, then deploy and complete Google's
authorization prompt. Copy the deployed URL ending in `/exec`; this is the
value for `NOTIFICATION_EMAIL_API_URL`. The endpoint is public so Render can
reach it, but it sends mail only when the shared token matches.

## 4. Configure Render

In the API service's **Environment** settings, add:

- `NOTIFICATION_EMAIL_API_URL`: the deployed `/exec` URL
- `NOTIFICATION_EMAIL_API_TOKEN`: the exact same token stored as `BRIDGE_TOKEN`

Save the settings and let Render redeploy. Keep `DASHBOARD_OTP_SECRET` set to
its own random value. Then request a signup code using an inbox you can access.
The API health endpoint does not send a test email; a real signup request is
the delivery check. Apps Script sends as the Google account that owns the web
app and is subject to that account's Apps Script mail quota.
