> ## Documentation Index
> Fetch the complete documentation index at: https://docs.x.com/llms.txt
> Use this file to discover all available pages before exploring further.

# User Search

> Search X users by keyword with the Enterprise tier User search endpoint to find accounts by name, handle, bio terms, and other public profile fields.

export const Button = ({href, children}) => {
  return <div className="not-prose group">
    <a href={href}>
      <button className="flex items-center space-x-2.5 py-1 px-4 bg-primary-dark dark:bg-white text-white dark:text-gray-950 rounded-full group-hover:opacity-[0.9] font-medium">
        <span>
          {children}
        </span>
        <svg width="3" height="24" viewBox="0 -9 3 24" class="h-6 rotate-0 overflow-visible"><path d="M0 0L3 3L0 6" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"></path></svg>
      </button>
    </a>
  </div>;
};

The User Search endpoint lets you search for users by keyword. Find users by name, username, or content in their bio.

## Overview

<CardGroup cols={2}>
  <Card title="Keyword search" icon="magnifying-glass">
    Search by name, username, or bio
  </Card>

  <Card title="Discover users" icon="user-plus">
    Find relevant accounts
  </Card>
</CardGroup>

***

## Endpoint

| Method | Endpoint                                       | Description      |
| :----- | :--------------------------------------------- | :--------------- |
| GET    | [`/2/users/search`](/x-api/users/search-users) | Search for users |

***

## Example request

```bash theme={null}
curl "https://api.x.com/2/users/search?\
query=python%20developer&\
user.fields=description,verified,public_metrics" \
  -H "Authorization: Bearer $BEARER_TOKEN"
```

## Example response

```json theme={null}
{
  "data": [
    {
      "id": "1234567890",
      "name": "Python Developer",
      "username": "pythondev",
      "description": "Building cool things with Python",
      "verified": false,
      "public_metrics": {
        "followers_count": 5000,
        "following_count": 200,
        "tweet_count": 1500
      }
    }
  ],
  "meta": {
    "result_count": 1
  }
}
```

***

## Getting started

<Note>
  **Prerequisites**

  * An approved [developer account](https://developer.x.com/en/portal/petition/essential/basic-info)
  * A [Project and App](/resources/fundamentals/developer-apps) in the Developer Console
  * Your App's [keys and tokens](/resources/fundamentals/authentication)
</Note>

<CardGroup cols={2}>
  <Card title="User lookup" icon="user" href="/x-api/users/lookup/introduction">
    Look up users by ID or username
  </Card>

  <Card title="API Reference" icon="code" href="/x-api/users/user-search">
    Full endpoint documentation
  </Card>
</CardGroup>
