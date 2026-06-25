> ## Documentation Index
> Fetch the complete documentation index at: https://docs.x.com/llms.txt
> Use this file to discover all available pages before exploring further.

# Communities Search

> The Communities Search endpoint lets you search for Communities by keyword. Reference for the Enterprise X API tier covering search.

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

The Communities Search endpoint lets you search for Communities by keyword. Discover Communities around topics of interest.

## Overview

<CardGroup cols={2}>
  <Card title="Keyword search" icon="magnifying-glass">
    Search Communities by name and description
  </Card>

  <Card title="Discover" icon="users-rectangle">
    Find Communities to join
  </Card>
</CardGroup>

***

## Endpoint

| Method | Endpoint                                                         | Description            |
| :----- | :--------------------------------------------------------------- | :--------------------- |
| GET    | [`/2/communities/search`](/x-api/communities/search-communities) | Search for Communities |

***

## Parameters

| Parameter          | Description                 |
| :----------------- | :-------------------------- |
| `query`            | Search query (required)     |
| `max_results`      | Results per page (max 100)  |
| `community.fields` | Additional Community fields |

***

## Example request

```bash theme={null}
curl "https://api.x.com/2/communities/search?\
query=Python&\
max_results=10&\
community.fields=name,description,member_count" \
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
  <Card title="Communities lookup" icon="users-rectangle" href="/x-api/communities/lookup/introduction">
    Look up Communities by ID
  </Card>

  <Card title="API Reference" icon="code" href="/x-api/communities/search-communities">
    Full endpoint documentation
  </Card>
</CardGroup>
