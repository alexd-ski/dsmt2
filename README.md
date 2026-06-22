


## dumb simple monitoring tool - two!


> An updated version of the Dumb Simple Monitoring Tool
>
> **disclaimer**: ai helped write this code!

### **background**: 
Display a single unified monitoring interface for (home) servers for 

- docker containers
- system services
- custom processes

Simply see if things are running, or not. Without any fluff.

Everything you want to see, with nothing you don't. Configurable in 3 minutes.

### demo: 

![demo](demo.png)


### configuration: 

Everything is in `dsmt2/config.json`

#### `dsmt2` itself:

```
dsmt": {
    # how often to auto-refresh the page and check status
    "update_interval": 10,

    # port for the daemon to run
    "port": 8000,
    # host ip, if not localhost
    "host": "100.105.14.7",

    # how you'd like the server to display
    "server_name": "Thor",
    "server_description": "Alex's new and improved server",

    # which service blocks to display
    "sections": {
      "docker": true,
      "systemd": true,
      "processes": true,
      "internet": true
    }
  },
```


#### docker containers

docker containers show a pre-determined set of attributes. The config merely includes or excludes by basic glob-filters for names.

```
  "docker": {
    "include_filter": ["*"],
    "exclude_filter": []
  },
```


#### systemd services

Systemd services are a json list of dicts, each dict is a service. 

```
  "systemd": {
    "sshd": {
      "query": "sshd",
      "description": "SSH",
      "ports": [22]
    }
  },
```


#### processes (`ps`)

Proccesses are a json list of dicts, each dict is a process.

```
  "ps": {
    "dsmt": {
      "query": "dsmt",
      "description": "This application",
      "ports": [8000]
    },
    "Gunicorn": {
      "query": "gunicorn",
      "description": "Python WSGI server",
      "ports": [8080]
    }
  },
```

#### internet monitoring

For monitoring your ping to a preconfigured server.

Reporting intervals take values of `<num><period>` where num is 1-10 and period is `s` (second), `m` (minute), `w` (week), or `y` (year). 


```
  "internet connection": {
    "host": "1.1.1.1",
    "interval": 60,
    "timeout": 5,
    "report_intervals": ["5m", "4w", "1Y"]
  }
}
111

