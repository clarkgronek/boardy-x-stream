> ## Documentation Index
> Fetch the complete documentation index at: https://docs.x.com/llms.txt
> Use this file to discover all available pages before exploring further.

# List Posts

> The List Posts endpoint lets you retrieve Posts from a List's timeline. Reference for the Enterprise X API tier covering list tweets.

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

The List Posts endpoint lets you retrieve Posts from a List's timeline. Get the latest Posts from all members of a List.

## Overview

<CardGroup cols={2}>
  <Card title="List timeline" icon="list">
    Get Posts from List members
  </Card>

  <Card title="Curated feed" icon="stream">
    Access your curated content feeds
  </Card>
</CardGroup>

***

## Endpoint

| Method | Endpoint                                             | Description           |
| :----- | :--------------------------------------------------- | :-------------------- |
| GET    | [`/2/lists/:id/tweets`](/x-api/lists/get-list-posts) | Get Posts from a List |

***

## Example request

```bash theme={null}
curl "https://api.x.com/2/lists/1234567890/tweets?\
tweet.fields=created_at,author_id,public_metrics&\
expansions=author_id&\
user.fields=username&\
max_results=100" \
  -H "Authorization: Bearer $BEARER_TOKEN"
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
  <Card title="Quickstart" icon="rocket" href="/x-api/lists/list-tweets/quickstart">
    Get Posts from a List
  </Card>

  <Card title="Integration guide" icon="book" href="/x-api/lists/list-tweets/integrate">
    Key concepts and best practices
  </Card>

  <Card title="List lookup" icon="list" href="/x-api/lists/list-lookup/introduction">
    Get List details
  </Card>

  <Card title="API Reference" icon="code" href="/x-api/lists/get-list-posts">
    Full endpoint documentation
  </Card>
</CardGroup>
