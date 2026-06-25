> ## Documentation Index
> Fetch the complete documentation index at: https://docs.x.com/llms.txt
> Use this file to discover all available pages before exploring further.

# User Lookup

> The User lookup endpoints let you retrieve profile information for one or more users. Reference for the Enterprise X API tier covering lookup.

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

The User lookup endpoints let you retrieve profile information for one or more users. Look up users by their ID, username, or get details for the currently authenticated user.

## Overview

<CardGroup cols={2}>
  <Card title="By ID" icon="fingerprint">
    Look up users by their unique user ID
  </Card>

  <Card title="By username" icon="at">
    Look up users by their @handle
  </Card>

  <Card title="Multiple users" icon="users">
    Retrieve up to 100 users per request
  </Card>

  <Card title="Authenticated user" icon="user-check">
    Get details for the current user
  </Card>
</CardGroup>

***

## Endpoints

| Method | Endpoint                                                              | Description                        |
| :----- | :-------------------------------------------------------------------- | :--------------------------------- |
| GET    | [`/2/users/:id`](/x-api/users/get-user-by-id)                         | Get user by ID                     |
| GET    | [`/2/users`](/x-api/users/get-users-by-ids)                           | Get users by IDs (up to 100)       |
| GET    | [`/2/users/by/username/:username`](/x-api/users/get-user-by-username) | Get user by username               |
| GET    | [`/2/users/by`](/x-api/users/get-users-by-usernames)                  | Get users by usernames (up to 100) |
| GET    | [`/2/users/me`](/x-api/users/get-my-user)                             | Get authenticated user             |

***

## Example request

```bash theme={null}
curl "https://api.x.com/2/users/by/username/XDevelopers?\
user.fields=created_at,description,public_metrics,verified" \
  -H "Authorization: Bearer $BEARER_TOKEN"
```

## Example response

```json theme={null}
{
  "data": {
    "id": "2244994945",
    "name": "X Developers",
    "username": "XDevelopers",
    "created_at": "2013-12-14T04:35:55.000Z",
    "description": "The voice of the X developer community",
    "verified": true,
    "public_metrics": {
      "followers_count": 583423,
      "following_count": 2048,
      "tweet_count": 14052,
      "listed_count": 1672
    }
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
  <Card title="User lookup quickstart" icon="rocket" href="/x-api/users/lookup/quickstart/user-lookup">
    Look up users by ID or username
  </Card>

  <Card title="Authenticated user quickstart" icon="user" href="/x-api/users/lookup/quickstart/authenticated-lookup">
    Get the current user's profile
  </Card>

  <Card title="Integration guide" icon="book" href="/x-api/users/lookup/integrate">
    Key concepts and best practices
  </Card>

  <Card title="API Reference" icon="code" href="/x-api/users/get-user-by-id">
    Full endpoint documentation
  </Card>
</CardGroup>
